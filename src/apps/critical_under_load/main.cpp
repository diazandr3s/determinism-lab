/*
 * critical_under_load: Determinism Lab Act 1 -- critical branch only.
 *
 * Pipeline: RoceReceiverOp -> CsiToBayerOp -> RoiReduceOp -> InstrumentationOp
 *
 * Headless by nature. Camera setup mirrors hololink examples/imx274_player.cpp.
 */

#include <getopt.h>
#include <sys/utsname.h>

#include <atomic>
#include <chrono>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <ctime>
#include <fstream>
#include <iostream>
#include <memory>
#include <sstream>
#include <string>
#include <thread>
#include <utility>

// HSB/RoCE front-end (T7000/Mini). Absent on the DGX Spark build (HAVE_HOLOLINK off).
#ifdef HAVE_HOLOLINK
#include <hololink/common/cuda_helper.hpp>
#include <hololink/core/data_channel.hpp>
#include <hololink/core/enumerator.hpp>
#include <hololink/core/hololink.hpp>
#include <hololink/core/logging.hpp>
#include <hololink/operators/csi_to_bayer/csi_to_bayer.hpp>
#include <hololink/operators/image_processor/image_processor.hpp>
#include <hololink/operators/linux_receiver/linux_receiver_op.hpp>
#ifdef HAVE_ROCE
#include <hololink/operators/roce_receiver/roce_receiver_op.hpp>
#endif
#include <hololink/sensors/camera/imx274/native_imx274_sensor.hpp>
#endif

#include <holoscan/holoscan.hpp>
// Holoscan-only ops used by BOTH front-ends (the Depth Anything load branch and viz
// run on every platform, HSB or USB), so these are never gated on hololink.
#include <holoscan/operators/format_converter/format_converter.hpp>
#include <holoscan/operators/holoviz/holoviz.hpp>
#include <holoscan/operators/inference/inference.hpp>
#include <holoscan/operators/v4l2_video_capture/v4l2_video_capture.hpp>
#ifdef HAVE_HOLOLINK
#include <holoscan/operators/bayer_demosaic/bayer_demosaic.hpp>
#endif

#include "knobs/knobs.hpp"

#include "common/metrics_wire.hpp"
#include "common/platform_probe.hpp"
#include "operators/arrival_stamp/arrival_stamp.hpp"
#include "operators/depth_colorize/depth_colorize.hpp"
#include "operators/gpu_load/null_sink.hpp"
#include "operators/instrumentation/instrumentation.hpp"
#include "operators/nbody/nbody.hpp"
#include "operators/ai_benchmark/ai_benchmark.hpp"
#include "capture/capture_source.hpp"
#include "operators/prep_stamp/prep_stamp.hpp"
#include "operators/roi_reduce/roi_reduce.hpp"

namespace {

// Config for the per-run metrics file (Stage C dashboard pulls it over SSH).
struct MetricsConfig {
    std::string metrics_dir; // empty => stream disabled
    std::string metrics_file; // computed: <dir>/run_<ts>_host<N>.bin
    int64_t host_id = 1; // 1=t7000 2=mini 3=spark
    int64_t source = 3; // 0=usb 1=linux 2=coe 3=roce
    int64_t gpu_target = 2; // 0=n/a 1=igpu 2=dgpu
    int64_t knobs = 0; // KnobBit bitmask
    bool result_sync = true; // block on D2H so t2=result-on-host (--no-result-sync to skip)
};

// Which critical-path kernel runs between receive and measure, plus its tuning dial.
// The measurement (t1 -> t2) is identical for every option, so they are directly comparable:
//   off   = no critical compute at all (pure pipeline floor)
//   roi   = 128^2 ROI mean (trivial; the original lightweight kernel)
//   nbody = all-pairs N-body step, N^2 work (the tunable heavy kernel)
struct WorkloadConfig {
    std::string kernel = "roi"; // off | roi | nbody
    int32_t bodies = 65536; // nbody only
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
    // DA3 exports a dynamic graph (one engine serves every ai_input_size), so true is right for
    // the T7000/Mini. The Spark still runs a STATIC DAv2 ViT-S engine built at a fixed 518, and
    // when dynamic_input_dims was introduced for DA3 it silently broke that host's AI branch --
    // the engine loaded fine and then every inference died. run_app.sh sets this next to the
    // engine it picks, because the two choices are really one choice.
    bool dynamic_input_dims = true;
};

// Build the selected critical kernel, or nullptr for "off". Both options take the frame as
// input and emit a single float, so the downstream instrumentation is identical either way.
std::shared_ptr<holoscan::Operator> make_critical_op(
    holoscan::Fragment& frag, const WorkloadConfig& w, const holoscan::ArgList& stream_args)
{
    if (w.kernel == "off") {
        return nullptr;
    }
    if (w.kernel == "nbody") {
        return frag.make_operator<determinism_lab::NBodyOp>("nbody",
            holoscan::Arg("bodies", w.bodies), holoscan::Arg("roi_width", 128),
            holoscan::Arg("roi_height", 128), stream_args);
    }
    return frag.make_operator<determinism_lab::RoiReduceOp>("roi_reduce",
        holoscan::Arg("roi_width", 128), holoscan::Arg("roi_height", 128), stream_args);
}

// USB/V4L2 baseline (DGX Spark, or any host via --source v4l2). Reuses the exact
// measurement tail of the HSB critical path:
//   V4L2VideoCaptureOp -> ArrivalStampOp (t1) -> FormatConverterOp (RGBA8888 tensor)
//     -> RoiReduceOp (128^2 mean) -> InstrumentationOp (t2).
// No hololink dependency, so it builds on the Spark's Holoscan-only image.
class UsbBaselineApp : public holoscan::Application {
public:
    UsbBaselineApp(std::string video_device, int32_t width, int32_t height,
        std::string pixel_format, float frame_rate, int64_t frame_limit, bool enable_load,
        const std::string& engine_path, const MetricsConfig& metrics, bool show_camera,
        bool show_depth, const determinism_lab::KnobConfig& knobs, const WorkloadConfig& workload)
        : video_device_(std::move(video_device))
        , width_(width)
        , height_(height)
        , pixel_format_(std::move(pixel_format))
        , frame_rate_(frame_rate)
        , frame_limit_(frame_limit)
        , enable_load_(enable_load)
        , engine_path_(engine_path)
        , metrics_(metrics)
        , show_camera_(show_camera)
        , show_depth_(show_depth)
        , knobs_(knobs)
        , workload_(workload)
    {
    }
    UsbBaselineApp() = delete;

    void compose() override
    {
        using namespace holoscan;

        std::shared_ptr<Condition> condition;
        if (frame_limit_) {
            condition = make_condition<CountCondition>("count", frame_limit_);
        } else {
            condition = make_condition<BooleanCondition>("ok", true);
        }

        // K3 green context (null when off/unsupported -> empty ArgLists -> default streams).
        auto gc = determinism_lab::make_green_context_pools(*this, knobs_);
        ArgList crit_stream, load_stream;
        if (gc.active) {
            crit_stream.add(Arg("cuda_stream_pool", gc.critical));
            load_stream.add(Arg("cuda_stream_pool", gc.load));
        } else {
            // Without K3 the operators fall back to GXF's INTERNAL default stream pool, whose
            // max_size is 5. Frame preparation added three more stream-using operators to the
            // critical branch and blew straight through it:
            //   [error] CudaStreamPool reached capacity(5), could not allocate more streams
            // which does not abort -- it just fails the allocation every frame and produces
            // enormous spikes (122 ms observed). Give both branches an explicit, generously
            // sized pool so the knob-off path is not quietly worse than the knob-on one.
            crit_stream.add(Arg("cuda_stream_pool",
                make_resource<CudaStreamPool>("sp_critical_default", 0, 0, 0, 1, 24)));
            load_stream.add(Arg("cuda_stream_pool",
                make_resource<CudaStreamPool>("sp_load_default", 0, 0, 0, 1, 24)));
        }

        // V4L2 capture converts to RGBA8888 by default (pass_through off). width/height/
        // frame_rate=0 means "device default"; pixel_format is a fourcc string (e.g. YUYV).
        auto source = make_operator<ops::V4L2VideoCaptureOp>("v4l2", condition,
            Arg("device", video_device_), Arg("width", static_cast<uint32_t>(width_)),
            Arg("height", static_cast<uint32_t>(height_)), Arg("frame_rate", frame_rate_),
            Arg("pixel_format", pixel_format_),
            Arg("allocator", make_resource<UnboundedAllocator>("v4l2_pool")));

        auto stamp = make_operator<determinism_lab::ArrivalStampOp>("arrival_stamp");

        // Critical branch: RGBA8888 passthrough into a named tensor so RoiReduceOp gets a
        // TensorMap, then the same ROI-mean -> Benchmark tail as the HSB path.
        auto format_converter = make_operator<ops::FormatConverterOp>("v4l2_fc",
            Arg("in_dtype", std::string("rgba8888")), Arg("out_dtype", std::string("rgba8888")),
            Arg("out_tensor_name", std::string("frame")),
            Arg("pool", make_resource<UnboundedAllocator>("v4l2_fc_pool")), crit_stream);

        // Selectable critical kernel (off / ROI mean / N-body).
        auto critical_op = make_critical_op(*this, workload_, crit_stream);

        // Frame-preparation boundary (tf). This path had NO prep stamp, so on the webcam hosts
        // the Frame Preparation chart was permanently empty while the other rows filled -- and
        // "critical compute" silently included the RGBA conversion, exactly the conflation the
        // separate span exists to remove. The HSB path has stamped tf since the four-measurement
        // work; this one was simply never updated to match.
        auto prep_stamp = make_operator<determinism_lab::PrepStampOp>("prep_stamp");

        // AI-branch latency channel (ai_ns). Also absent here, which is the other half of the
        // same omission: with --load the antagonist ran and loaded the GPU, but nothing measured
        // it, so the AI Workload chart stayed empty on this front-end too.
        auto ai_channel = make_resource<determinism_lab::AiLatencyChannel>("ai_channel");

        const int64_t record_capacity = frame_limit_ ? frame_limit_ : 4096;
        auto instrumentation = make_operator<determinism_lab::InstrumentationOp>(
            "instrumentation", Arg("record_capacity", record_capacity),
            Arg("print_every", int64_t { 30 }), Arg("metrics_file", metrics_.metrics_file),
            Arg("result_sync", metrics_.result_sync), Arg("ai_channel", ai_channel));

        add_flow(source, stamp, { { "signal", "input" } });
        add_flow(stamp, format_converter, { { "output", "source_video" } });
        add_flow(format_converter, prep_stamp, { { "tensor", "input" } });
        if (critical_op) {
            add_flow(prep_stamp, critical_op, { { "output", "input" } });
            add_flow(critical_op, instrumentation, { { "output", "input" } });
        } else {
            // "off": measure the bare pipeline with no critical compute at all.
            add_flow(prep_stamp, instrumentation, { { "output", "input" } });
        }

        std::vector<std::shared_ptr<Operator>> critical_ops {
            source, stamp, format_converter, prep_stamp, instrumentation,
        };
        if (critical_op) {
            critical_ops.push_back(critical_op);
        }
        std::vector<std::shared_ptr<Operator>> load_ops;

        // Optional camera-view Holoviz: a second consumer of the RGBA frame off the arrival
        // stamp. Metadata OFF (like the HSB viz) so it never races the critical metadata.
        if (show_camera_) {
            auto holoviz_camera = make_operator<ops::HolovizOp>("holoviz_camera",
                Arg("headless", false), Arg("framebuffer_srgb", true),
                Arg("window_title", std::string("Determinism Lab -- Camera")));
            holoviz_camera->enable_metadata(false);
            add_flow(stamp, holoviz_camera, { { "output", "receivers" } });
        }

        // The load branch is scoped so the critical-branch thread pinning (K1/K2) below runs
        // whether or not the antagonist is enabled.
        if (enable_load_) {
        // GPU-load branch (Depth Anything ViT-S) -- the antagonist that saturates the GPU
        // against the critical path. Present on ALL platforms so the contention story is the
        // same everywhere. The V4L2 frame is already RGBA8888, so unlike the Bayer/HSB path we
        // need only a single FormatConverter to reach the engine input (RGB 518x518 float32).
        auto fc_load = make_operator<ops::FormatConverterOp>("v4l2_fc_load",
            Arg("in_dtype", std::string("rgba8888")),
            Arg("out_tensor_name", std::string("preprocessed")),
            Arg("out_dtype", std::string("float32")), Arg("resize_width", workload_.ai_input_size),
            Arg("resize_height", workload_.ai_input_size), Arg("scale_min", 0.0F), Arg("scale_max", 1.0F),
            Arg("out_channel_order", std::vector<int> { 0, 1, 2 }),
            Arg("pool", make_resource<UnboundedAllocator>("v4l2_fc_load_pool")), load_stream);

        ops::InferenceOp::DataMap model_path_map;
        model_path_map.insert("depth", engine_path_);
        ops::InferenceOp::DataVecMap pre_processor_map;
        pre_processor_map.insert("depth", { "preprocessed" });
        ops::InferenceOp::DataVecMap inference_map;
        inference_map.insert("depth", { "inference_output" });
        auto da_inference = make_operator<ops::InferenceOp>("da_inference",
            Arg("backend", std::string("trt")), Arg("model_path_map", model_path_map),
            Arg("pre_processor_map", pre_processor_map), Arg("inference_map", inference_map),
            Arg("is_engine_path", true), Arg("input_on_cuda", true), Arg("output_on_cuda", true),
            Arg("enable_fp16", true),
            // The DA3 engine has dynamic height/width. Without this holoinfer treats the binding
            // as fixed-rank and rejects Holoscan's rank-3 HWC tensor with "Input tensor
            // preprocessed has rank: 3, Model expects the rank to be 4" -- which is why the
            // static DA2 engines worked and the dynamic DA3 one did not.
            Arg("dynamic_input_dims", workload_.dynamic_input_dims),
            // CUDA Graphs (on by default) are incompatible with this dynamic-shape path: TRT
            // reports "CUDA Graphs enabled but allocated blocking CUDA stream; falling back to
            // internally-created non-blocking stream", then enqueueV3 dies inside the capture
            // with cudaErrorStreamCaptureInvalidated. Graph capture buys little here anyway --
            // this is one big ViT enqueue per frame, not a long tail of small launches.
            Arg("enable_cuda_graphs", false),
            Arg("allocator", make_resource<UnboundedAllocator>("v4l2_inference_pool")),
            load_stream);
        load_ops = { fc_load, da_inference };

        // Metadata OFF on the whole load/viz branch (discard-output antagonist): a second
        // metadata-consuming fan-out off the stamp would race MetadataDictionary::update on
        // the multithreaded scheduler (see the HSB load-branch note).
        for (auto& op : { std::static_pointer_cast<holoscan::Operator>(fc_load),
                 std::static_pointer_cast<holoscan::Operator>(da_inference) }) {
            op->enable_metadata(false);
        }

        // AiStampOp opens the AI span at the same place the HSB path does: where the frame enters
        // the branch, BEFORE any preprocessing, so ai_ns is the branch end to end rather than
        // just the inference call.
        auto ai_stamp = make_operator<determinism_lab::AiStampOp>(
            "ai_stamp", Arg("channel", ai_channel));
        ai_stamp->enable_metadata(false);
        add_flow(stamp, ai_stamp, { { "output", "input" } });
        add_flow(ai_stamp, fc_load, { { "output", "source_video" } });
        add_flow(fc_load, da_inference, { { "tensor", "receivers" } });

        // Unconditional, for the same reason as the HSB path: gated on !show_depth_ it vanished
        // from the graph whenever the depth viewer was on, taking the AI measurement with it.
        auto ai_bench = make_operator<determinism_lab::AiBenchmarkOp>(
            "ai_benchmark", Arg("channel", ai_channel), Arg("print_every", int64_t { 300 }));
        ai_bench->enable_metadata(false);
        add_flow(da_inference, ai_bench, { { "transmitter", "input" } });

        if (show_depth_) {
            auto depth_colorize = make_operator<determinism_lab::DepthColorizeOp>("depth_colorize");
            auto holoviz_depth = make_operator<ops::HolovizOp>("holoviz_depth",
                Arg("headless", false), Arg("framebuffer_srgb", true),
                Arg("window_title", std::string("Determinism Lab -- Depth")));
            for (auto& op : { std::static_pointer_cast<holoscan::Operator>(depth_colorize),
                     std::static_pointer_cast<holoscan::Operator>(holoviz_depth) }) {
                op->enable_metadata(false);
            }
            add_flow(da_inference, depth_colorize, { { "transmitter", "input" } });
            add_flow(depth_colorize, holoviz_depth, { { "output", "receivers" } });
        }
        }  // end if (enable_load_)

        // K1/K2: pin the two branches onto their own worker threads/cores. On the Spark (non-RT
        // DGX-OS kernel) K1 auto-degrades to default-priority pinning (have_rt_kernel=false).
        determinism_lab::apply_thread_pinning(*this, knobs_, critical_ops, load_ops);
    }

private:
    const std::string video_device_;
    const int32_t width_;
    const int32_t height_;
    const std::string pixel_format_;
    const float frame_rate_;
    const int64_t frame_limit_;
    const bool enable_load_ = false;
    const std::string engine_path_;
    const MetricsConfig metrics_;
    const bool show_camera_ = false;
    const bool show_depth_ = false;
    const determinism_lab::KnobConfig knobs_;
    const WorkloadConfig workload_;
};

#ifdef HAVE_HOLOLINK
class CriticalUnderLoadApp : public holoscan::Application {
public:
    explicit CriticalUnderLoadApp(CUcontext cuda_context, int cuda_device_ordinal,
        hololink::DataChannel& hololink_channel, const std::string& ibv_name, uint32_t ibv_port,
        std::shared_ptr<hololink::sensors::NativeImx274Sensor> camera,
        hololink::sensors::imx274_mode::Mode camera_mode, int64_t frame_limit, bool enable_load,
        const std::string& engine_path, const MetricsConfig& metrics, bool show_camera,
        bool show_depth, const determinism_lab::KnobConfig& knobs, const WorkloadConfig& workload,
        const std::string& transport)
        : cuda_context_(cuda_context)
        , transport_(transport)
        , cuda_device_ordinal_(cuda_device_ordinal)
        , hololink_channel_(hololink_channel)
        , ibv_name_(ibv_name)
        , ibv_port_(ibv_port)
        , camera_(camera)
        , camera_mode_(camera_mode)
        , frame_limit_(frame_limit)
        , enable_load_(enable_load)
        , engine_path_(engine_path)
        , metrics_(metrics)
        , show_camera_(show_camera)
        , show_depth_(show_depth)
        , knobs_(knobs)
        , workload_(workload)
    {
    }
    CriticalUnderLoadApp() = delete;

    void compose() override
    {
        using namespace holoscan;

        std::shared_ptr<Condition> condition;
        if (frame_limit_) {
            condition = make_condition<CountCondition>("count", frame_limit_);
        } else {
            condition = make_condition<BooleanCondition>("ok", true);
        }
        camera_->set_mode(camera_mode_);

        // K3: green-context SM partitions. Pools are null when K3 is off/unsupported, in which
        // case these ArgLists stay empty and every operator keeps its default stream. When
        // active, the critical kernel is bound to the critical partition and the load branch to
        // the load partition, so the antagonist physically cannot occupy the critical SMs.
        auto gc = determinism_lab::make_green_context_pools(*this, knobs_);
        ArgList crit_stream, load_stream;
        if (gc.active) {
            crit_stream.add(Arg("cuda_stream_pool", gc.critical));
            load_stream.add(Arg("cuda_stream_pool", gc.load));
        } else {
            // Without K3 the operators fall back to GXF's INTERNAL default stream pool, whose
            // max_size is 5. Frame preparation added three more stream-using operators to the
            // critical branch and blew straight through it:
            //   [error] CudaStreamPool reached capacity(5), could not allocate more streams
            // which does not abort -- it just fails the allocation every frame and produces
            // enormous spikes (122 ms observed). Give both branches an explicit, generously
            // sized pool so the knob-off path is not quietly worse than the knob-on one.
            crit_stream.add(Arg("cuda_stream_pool",
                make_resource<CudaStreamPool>("sp_critical_default", 0, 0, 0, 1, 24)));
            load_stream.add(Arg("cuda_stream_pool",
                make_resource<CudaStreamPool>("sp_load_default", 0, 0, 0, 1, 24)));
        }

        // Block counts have to cover the pipeline's in-flight depth, and that depth is set by the
        // SLOWEST consumer, not by this operator. On the Thor iGPU with the AI branch and both
        // viewers running, a frame takes ~55 ms (max 678 ms) instead of ~2 ms, so buffers pile up
        // and an allocation eventually fails -- which surfaces as
        //     failed to create out_message
        // and kills the app outright, a few seconds in. Deeper pools let an over-budget host
        // degrade into latency (which the charts then show honestly) instead of crashing.
        constexpr int kPoolBlocks = 8;

        // INGEST, behind one interface. Everything from "reach the sensor" to "hand over a
        // prepared frame" now lives in CaptureSource, which is the only part of this application
        // that genuinely differs between machines. What used to be here -- a pool, a CSI
        // converter, an `#ifdef HAVE_ROCE` picking the receiver at COMPILE time, an image
        // processor and a demosaic -- was duplicated in critical_ucxx and partly again in
        // run_app.sh, and nearly every platform defect on this bench lived in one of those seams.
        //
        // The `#ifdef` is the part worth being glad to see go: it baked the transport choice into
        // the binary, so the Spark could not select RoCE when its ConnectX is finally cabled
        // without someone rebuilding. `transport` is a runtime string now; "auto" picks the
        // fastest ingest the machine can actually do right now.
        determinism_lab::CaptureConfig cap_cfg;
        cap_cfg.stream = crit_stream;
        cap_cfg.condition = condition;
        cap_cfg.pool_blocks = kPoolBlocks;
        cap_cfg.transport = transport_;
        cap_cfg.cuda_context = cuda_context_;
        cap_cfg.cuda_device_ordinal = cuda_device_ordinal_;
        cap_cfg.channel = &hololink_channel_;
        cap_cfg.camera = camera_.get();
        cap_cfg.ibv_name = ibv_name_;
        cap_cfg.ibv_port = ibv_port_;
        auto capture = determinism_lab::make_capture_source(cap_cfg);
        const auto capture_graph = capture->compose(*this);
        // The sidecar's `source` was already settled in main() by asking this same factory the
        // same question -- it has to be, because the sidecar is written before the graph is built.
        // Printing the description here is the confirmation that the two agree, in the one place
        // where the choice is actually acted on.
        std::cout << "capture: " << capture->description() << std::endl;

        // Selectable critical kernel (off / ROI mean / N-body).
        auto critical_op = make_critical_op(*this, workload_, crit_stream);

        const int64_t record_capacity = frame_limit_ ? frame_limit_ : 4096;
        // Shared AI-latency channel: the AI branch publishes into it and InstrumentationOp
        // reads it. Not metadata, because the AI branch runs with metadata disabled by design.
        auto ai_channel = make_resource<determinism_lab::AiLatencyChannel>("ai_channel");
        auto instrumentation_operator = make_operator<determinism_lab::InstrumentationOp>(
            "instrumentation", Arg("record_capacity", record_capacity),
            Arg("print_every", int64_t { 60 }), Arg("metrics_file", metrics_.metrics_file),
            Arg("result_sync", metrics_.result_sync), Arg("ai_channel", ai_channel));

        // FRAME PREPARATION, now measured as its own span. Optical-black correction and
        // demosaic are ISP/ingestion work: every camera application pays them and none of them
        // are application logic. Putting them on the measured path -- and marking the boundary
        // with PrepStampOp (tf) -- means "critical compute" finally means just the application
        // kernel, and the kernel operates on a real RGB image instead of raw CFA data.
        //
        // Cost: the headline t1->t2 number gets split, and the prep half is not small. That is
        // the honest trade: a representative pipeline with a visible ingestion cost, rather than
        // a flattering number that quietly excluded work every real system does.
        // Frame geometry comes from the SOURCE, not the camera. The camera pointer only exists on
        // the sensor-bridge path, and depending on it here is what forced a second application
        // class for the webcam. Asking the source keeps these branches front-end agnostic.
        const int prep_bayer_format = capture->bayer_format();
        const int frame_w = capture->frame_width();
        const int frame_h = capture->frame_height();
        // ONE ImageProcessorOp for the whole application, shared by every branch.
        //
        // This operator works IN PLACE -- optical_black_correction and white_balance_gains both
        // write through input_tensor->pointer(), and it re-emits the SAME entity rather than
        // allocating an output. There used to be THREE of them (prep, camera view, AI branch),
        // each hanging off the csi_to_bayer fan-out. Holoscan fan-out shares the buffer, so the
        // same 4K Bayer frame was optical-black-subtracted and white-balanced up to three times,
        // racing on the multithreaded scheduler. That is what made the camera view look like a
        // broken demosaic, it got worse as more branches were enabled, and it silently corrupted
        // the CRITICAL path's own input -- the frame the headline number is computed from.
        //
        // Correcting once and fanning out AFTER is both correct and cheaper: BayerDemosaicOp
        // reads this buffer and writes into its own pool, so the three demosaics are read-only
        // consumers and cannot interfere with each other.
        // The correct-once-then-fan-out shape now lives inside HsbSource, which is where the
        // reasoning belongs -- it is a property of the ingest chain, not of this application.
        // `capture_graph.tee` IS that single corrected-Bayer frame; consumers below attach there
        // and demosaic for themselves, exactly as before.
        auto image_processor = capture_graph.tee;
        // 8 blocks, not 3: the block count has to cover the pipeline's in-flight depth, and that
        // depth is set by how slow the CRITICAL KERNEL is. Three was sized against the 0.5 ms
        // ROI kernel; N-Body at 128k takes ~10 ms per frame, so buffers pile up and the pool
        // runs dry with "Too many chunks allocated, memory of size 66355200 not available" --
        // every frame, which looked like N-Body simply refusing to start.
        auto prep_stamp = make_operator<determinism_lab::PrepStampOp>("prep_stamp");

        // Ingest is already wired internally; the app only has to say where the measured spine
        // begins. Everything from here down -- PrepStampOp (tf), the critical kernel,
        // InstrumentationOp -- is identical on every platform, which is what makes the
        // cross-platform comparison mean anything.
        add_flow(capture_graph.prepared, prep_stamp, { { capture_graph.prepared_port, "input" } });
        if (critical_op) {
            add_flow(prep_stamp, critical_op, { { "output", "input" } });
            add_flow(critical_op, instrumentation_operator, { { "output", "input" } });
        } else {
            // "off": measure the bare pipeline with no critical compute at all.
            add_flow(prep_stamp, instrumentation_operator, { { "output", "input" } });
        }

        // Critical branch operators (K1/K2 pin these to their own worker/core). The camera-view
        // Holoviz fan-out (below) is deliberately excluded — it is a separate rendering load.
        // The ingest operators come from the source rather than being named here: which ones
        // exist depends on the transport (CoE is its own converter and has no CsiToBayerOp), so
        // a hand-maintained list would go stale the first time a transport was added.
        std::vector<std::shared_ptr<Operator>> critical_ops = capture_graph.operators;
        critical_ops.push_back(std::static_pointer_cast<Operator>(prep_stamp));
        critical_ops.push_back(std::static_pointer_cast<Operator>(instrumentation_operator));
        if (critical_op) {
            critical_ops.push_back(critical_op);
        }
        std::vector<std::shared_ptr<Operator>> load_ops;

        const int bayer_format_viz = prep_bayer_format;

        // Optional camera-view Holoviz (--show-camera): a second consumer of the CORRECTED
        // Bayer frame. It used to run its own ImageProcessorOp, which -- since that operator
        // works in place on a shared buffer -- meant enabling the camera view silently corrupted
        // the critical path's pixels. It now demosaics the shared correction and presents it.
        // Purpose is unchanged: put GPU rendering load next to the critical path so we can
        // measure whether rendering perturbs it. Metadata is OFF on every op here so this
        // fan-out never races the critical branch's metadata merge.
        if (show_camera_) {
            const uint32_t rgba_components_per_pixel = 4;
            auto demosaic_camera_pool = make_resource<BlockMemoryPool>("demosaic_pool_camera",
                1, // device memory
                static_cast<uint64_t>(frame_w) * rgba_components_per_pixel * sizeof(uint16_t)
                    * frame_h,
                kPoolBlocks);
            auto demosaic_camera = make_operator<ops::BayerDemosaicOp>("demosaic_camera",
                Arg("pool", demosaic_camera_pool), Arg("generate_alpha", true),
                Arg("alpha_value", 65535), Arg("bayer_grid_pos", int(bayer_format_viz)),
                Arg("interpolation_mode", 0));

            auto holoviz_camera = make_operator<ops::HolovizOp>("holoviz_camera",
                Arg("headless", false), Arg("framebuffer_srgb", true),
                Arg("window_title", std::string("Determinism Lab -- Camera")));

            for (auto& op : {
                     std::static_pointer_cast<holoscan::Operator>(demosaic_camera),
                     std::static_pointer_cast<holoscan::Operator>(holoviz_camera),
                 }) {
                op->enable_metadata(false);
            }

            add_flow(image_processor, demosaic_camera, { { "output", "receiver" } });
            add_flow(demosaic_camera, holoviz_camera, { { "transmitter", "receivers" } });
        }

        // The load branch is scoped so the critical-branch thread pinning (K1/K2) below runs
        // whether or not the antagonist is enabled.
        if (enable_load_) {
        // GPU-load branch (Depth Anything): fan out the CORRECTED Bayer frame, run the heavy
        // transformer to create GPU contention, discard the result. Exists only to pressure the
        // shared GPU against the critical branch. It, too, used to apply its own in-place
        // ImageProcessorOp to the shared buffer -- so merely enabling the antagonist changed the
        // pixels the critical path measured. It now demosaics the shared correction.
        const int bayer_format = prep_bayer_format;
        const uint32_t rgba_components_per_pixel = 4;
        auto demosaic_pool = make_resource<BlockMemoryPool>("demosaic_pool_load",
            1, // device memory
            static_cast<uint64_t>(frame_w) * rgba_components_per_pixel * sizeof(uint16_t)
                * frame_h,
            kPoolBlocks);
        auto demosaic_load = make_operator<ops::BayerDemosaicOp>("demosaic_load",
            Arg("pool", demosaic_pool), Arg("generate_alpha", true), Arg("alpha_value", 65535),
            Arg("bayer_grid_pos", int(bayer_format)), Arg("interpolation_mode", 0), load_stream);

        // Preprocess to the engine input (RGB 518x518 float32 [0,1], matching the holohub
        // depth_anything_v2 app; NO ImageNet mean/std). FormatConverter only reaches float32
        // from 8-bit RGBA, so from the demosaic's RGBA-16 we chain: RGBA16 -> RGB888 (+resize)
        // -> RGBA8888 -> float32. Extra GPU work here is harmless (even helpful) for an
        // antagonist branch whose output is discarded; the critical branch is what we measure.
        // Resize is only supported on 8-bit data, so it happens in the final rgba8888->float32
        // stage (as in holohub), not on the 16-bit input.
        auto fc1 = make_operator<ops::FormatConverterOp>("fc1_load",
            Arg("in_dtype", std::string("rgba16161616")), Arg("out_dtype", std::string("rgb888")),
            Arg("pool", make_resource<UnboundedAllocator>("fc1_pool_load")), load_stream);
        auto fc2 = make_operator<ops::FormatConverterOp>("fc2_load",
            Arg("in_dtype", std::string("rgb888")), Arg("out_dtype", std::string("rgba8888")),
            Arg("pool", make_resource<UnboundedAllocator>("fc2_pool_load")), load_stream);
        auto format_converter_load = make_operator<ops::FormatConverterOp>("fc3_load",
            Arg("in_dtype", std::string("rgba8888")),
            Arg("out_tensor_name", std::string("preprocessed")),
            Arg("out_dtype", std::string("float32")), Arg("resize_width", workload_.ai_input_size),
            Arg("resize_height", workload_.ai_input_size), Arg("scale_min", 0.0F), Arg("scale_max", 1.0F),
            Arg("out_channel_order", std::vector<int>{ 0, 1, 2 }),
            Arg("pool", make_resource<UnboundedAllocator>("fc3_pool_load")), load_stream);

        // Depth Anything TensorRT engine. model "depth" -> preprocessed input tensor;
        // output named "inference_output" (engine bindings INPUT__0 / output_old handled
        // internally by InferenceOp).
        ops::InferenceOp::DataMap model_path_map;
        model_path_map.insert("depth", engine_path_);
        ops::InferenceOp::DataVecMap pre_processor_map;
        pre_processor_map.insert("depth", { "preprocessed" });
        ops::InferenceOp::DataVecMap inference_map;
        inference_map.insert("depth", { "inference_output" });
        auto da_inference = make_operator<ops::InferenceOp>("da_inference",
            Arg("backend", std::string("trt")), Arg("model_path_map", model_path_map),
            Arg("pre_processor_map", pre_processor_map), Arg("inference_map", inference_map),
            Arg("is_engine_path", true), Arg("input_on_cuda", true), Arg("output_on_cuda", true),
            Arg("enable_fp16", true),
            // The DA3 engine has dynamic height/width. Without this holoinfer treats the binding
            // as fixed-rank and rejects Holoscan's rank-3 HWC tensor with "Input tensor
            // preprocessed has rank: 3, Model expects the rank to be 4" -- which is why the
            // static DA2 engines worked and the dynamic DA3 one did not.
            Arg("dynamic_input_dims", workload_.dynamic_input_dims),
            // CUDA Graphs (on by default) are incompatible with this dynamic-shape path: TRT
            // reports "CUDA Graphs enabled but allocated blocking CUDA stream; falling back to
            // internally-created non-blocking stream", then enqueueV3 dies inside the capture
            // with cudaErrorStreamCaptureInvalidated. Graph capture buys little here anyway --
            // this is one big ViT enqueue per frame, not a long tail of small launches.
            Arg("enable_cuda_graphs", false),
            Arg("allocator", make_resource<UnboundedAllocator>("inference_pool_load")),
            load_stream);

        // Load-branch operators (K1/K2 pin these to a separate worker/core so the antagonist
        // never shares the critical branch's thread).
        load_ops = { demosaic_load, fc1, fc2, format_converter_load,
            da_inference };

        // The load branch is a discard-output antagonist that needs no frame metadata.
        // With app metadata enabled + fan-out + the multithreaded scheduler, having a
        // SECOND branch merge csi_to_bayer's metadata concurrently races in
        // MetadataDictionary::update and intermittently segfaults. Disabling metadata on
        // the load-branch ops removes that second consumer while the critical branch keeps
        // metadata (needed for PTP timestamps after the HSB FPGA reflash).
        for (auto& op : {
                 std::static_pointer_cast<holoscan::Operator>(demosaic_load),
                 std::static_pointer_cast<holoscan::Operator>(fc1),
                 std::static_pointer_cast<holoscan::Operator>(fc2),
                 std::static_pointer_cast<holoscan::Operator>(format_converter_load),
                 std::static_pointer_cast<holoscan::Operator>(da_inference) }) {
            op->enable_metadata(false);
        }

        auto ai_stamp = make_operator<determinism_lab::AiStampOp>(
            "ai_stamp", Arg("channel", ai_channel));
        ai_stamp->enable_metadata(false);
        add_flow(image_processor, ai_stamp, { { "output", "input" } });
        add_flow(ai_stamp, demosaic_load, { { "output", "receiver" } });
        add_flow(demosaic_load, fc1, { { "transmitter", "source_video" } });
        add_flow(fc1, fc2, { { "tensor", "source_video" } });
        add_flow(fc2, format_converter_load, { { "tensor", "source_video" } });
        add_flow(format_converter_load, da_inference, { { "tensor", "receivers" } });

        // AiBenchmarkOp consumes the inference output, syncs the stream and publishes the AI
        // branch's end-to-end latency (the fourth measurement) before dropping it. It is created
        // UNCONDITIONALLY: it used to live in the else-branch below, so enabling --show-depth
        // removed it from the graph entirely and nothing closed the ai_ns span -- the AI Workload
        // chart went blank on every machine the moment the depth viewer was turned on.
        // With the viewer on it simply becomes a second consumer of the same output, which is
        // what critical_ucxx's ai role already does, and which keeps the measurement point
        // identical either way (terminal consumer, same stream sync, both cases).
        auto ai_bench = make_operator<determinism_lab::AiBenchmarkOp>(
            "ai_benchmark", Arg("channel", ai_channel), Arg("print_every", int64_t { 300 }));
        ai_bench->enable_metadata(false);
        add_flow(da_inference, ai_bench, { { "transmitter", "input" } });

        if (show_depth_) {
            // Optional depth-map Holoviz (--show-depth, requires --load): route the Depth
            // Anything output to a colorize op that min-max normalizes the 1x518x518 float32
            // depth to an RGBA8888 grayscale image, then present it. This adds a SECOND
            // Holoviz (GPU graphics load) alongside the camera view. Metadata OFF on all ops
            // (they sit on the metadata-off load branch downstream of da_inference).
            auto depth_colorize = make_operator<determinism_lab::DepthColorizeOp>("depth_colorize");
            auto holoviz_depth = make_operator<ops::HolovizOp>("holoviz_depth",
                Arg("headless", false), Arg("framebuffer_srgb", true),
                Arg("window_title", std::string("Determinism Lab -- Depth")));
            for (auto& op : { std::static_pointer_cast<holoscan::Operator>(depth_colorize),
                     std::static_pointer_cast<holoscan::Operator>(holoviz_depth) }) {
                op->enable_metadata(false);
            }
            add_flow(da_inference, depth_colorize, { { "transmitter", "input" } });
            add_flow(depth_colorize, holoviz_depth, { { "output", "receivers" } });
        }
        }  // end if (enable_load_)

        // K1/K2: pin the two branches onto their own worker threads/cores (SCHED_FIFO for the
        // critical branch under K1). No-op when neither pinning knob is set.
        determinism_lab::apply_thread_pinning(*this, knobs_, critical_ops, load_ops);
    }

private:
    const CUcontext cuda_context_;
    const std::string transport_;   // "auto" | roce | sockets | coe | v4l2 -- resolved at runtime
    const int cuda_device_ordinal_;
    hololink::DataChannel& hololink_channel_;
    const std::string ibv_name_;
    const uint32_t ibv_port_;
    std::shared_ptr<hololink::sensors::NativeImx274Sensor> camera_;
    hololink::sensors::imx274_mode::Mode camera_mode_;
    const int64_t frame_limit_;
    const bool enable_load_ = false;
    const std::string engine_path_;
    const MetricsConfig metrics_;
    const bool show_camera_ = false;
    const bool show_depth_ = false;
    const determinism_lab::KnobConfig knobs_;
    const WorkloadConfig workload_;
};

// ptp_synchronize() only waits for FPGA_PTP_SYNC_STAT (sync messages seen);
// after hololink->reset() the FPGA PTP servo still needs tens of seconds to
// pull its clock onto the master. Poll the offset-from-master register until
// it stays small, so t0 and the host clock really share a time domain.
/*
 * Sample the FPGA's PTP offset-from-master DURING the run, not just once before it.
 *
 * This settles a question three separate investigations failed to answer: photon->memory (t1 - t0)
 * grows over a long run, and there are three candidate explanations that a growth RATE alone
 * cannot tell apart, because they all produce the same signature.
 *
 *   1. the two clocks are drifting        -> offset grows in step with t1 - t0
 *   2. the bridge really is getting later -> offset stays flat while t1 - t0 grows
 *   3. PTP keeps getting knocked over     -> offset jumps at app restarts / link bounces
 *
 * Putting the offset next to t1 - t0 on the same timeline distinguishes all three in one run.
 * Suspicion for (3) is concrete: ptp4l was observed to have assumed the grand-master role only
 * ~96 s before it was inspected, on a host up for four days -- something bounces that link, and
 * run_app.sh resets the bridge on every cold start.
 *
 * Register reads are serialised inside hololink by execute_mutex_ ("protects command/response
 * transactions with the device"), so this is safe to call from its own thread. It is still OPT-IN
 * (--ptp-monitor) and slow (1 Hz): the whole point of this application is that nothing perturbs
 * the measured path, and an unrequested extra transaction per second is exactly the kind of thing
 * that would quietly widen a tail and be blamed on something else.
 */
void start_ptp_monitor(const std::shared_ptr<hololink::Hololink>& hololink,
    const std::string& path, std::shared_ptr<std::atomic<bool>> stop)
{
    std::thread([hololink, path, stop] {
        std::FILE* f = std::fopen(path.c_str(), "a");
        if (!f) {
            std::cerr << "ptp-monitor: cannot open " << path << std::endl;
            return;
        }
        // Header only for a fresh file, so repeated runs append into one continuous timeline.
        if (std::ftell(f) == 0) {
            std::fprintf(f, "host_unix_ns,ofm_ns\n");
        }
        while (!stop->load(std::memory_order_relaxed)) {
            struct timespec ts;
            clock_gettime(CLOCK_REALTIME, &ts);
            const int64_t now_ns = int64_t(ts.tv_sec) * 1000000000LL + ts.tv_nsec;
            // Signed: the FPGA can be ahead of or behind the master, and the sign is what says
            // which way an accumulated offset is pushing t1 - t0.
            //
            // NEVER let this throw. hololink::TimeoutError comes out of read_uint32 whenever the
            // control channel is busy -- notably when the OTHER host attached to this bridge is
            // configuring it, which is a routine event on a two-host bench. Uncaught, it reached
            // std::terminate and killed the whole application: a DIAGNOSTIC took down the
            // measurement it was there to observe, which is the worst possible failure mode for
            // an instrument. Skip the sample and carry on; a gap in the offset trace costs
            // nothing, a dead run costs the experiment.
            try {
                const int32_t ofm
                    = static_cast<int32_t>(hololink->read_uint32(hololink::FPGA_PTP_OFM));
                std::fprintf(f, "%lld,%d\n", static_cast<long long>(now_ns), ofm);
                std::fflush(f);
            } catch (const std::exception& e) {
                std::fprintf(f, "%lld,NaN\n", static_cast<long long>(now_ns));
                std::fflush(f);
                std::cerr << "ptp-monitor: read failed (" << e.what() << "); continuing"
                          << std::endl;
            }
            std::this_thread::sleep_for(std::chrono::seconds(1));
        }
        std::fclose(f);
    }).detach();
}

/*
 * Measure TRUE end-to-end latency by changing something at the sensor and finding out which frame
 * the change arrives in. The software equivalent of waving a hand in front of the lens.
 *
 * This exists because the whole photon->memory question reduces to one thing that timestamps
 * cannot answer: are the frames actually late, or is only the label on them late? A stamp can lie.
 * The arrival of a real change in the PIXELS cannot.
 *
 * Step the digital gain at a known host time and watch roi_mean, which InstrumentationOp already
 * records for every frame. Then:
 *
 *     change appears ~1-3 frames later (under ~50 ms)   -> frames are ON TIME, the stamp is wrong
 *     change appears ~40 frames later  (~700 ms)        -> frames really ARE that late
 *
 * A 40x separation needs no statistics to read, and it settles the question without inspecting the
 * board or trusting any timestamp -- including the ones under suspicion.
 */
void start_latency_probe(const std::shared_ptr<hololink::sensors::NativeImx274Sensor>& camera,
    const std::string& path, std::shared_ptr<std::atomic<bool>> stop)
{
    std::thread([camera, path, stop] {
        std::FILE* f = std::fopen(path.c_str(), "a");
        if (!f) {
            std::cerr << "latency-probe: cannot open " << path << std::endl;
            return;
        }
        if (std::ftell(f) == 0) {
            std::fprintf(f, "host_unix_ns,gain\n");
        }
        // 4 is the value the app sets at startup; 8 is one stop brighter, which moves roi_mean far
        // enough to find unambiguously without saturating the sensor.
        const int gains[2] = { 4, 8 };
        int i = 0;
        while (!stop->load(std::memory_order_relaxed)) {
            // Sleep FIRST so the pipeline is settled before the first step, and in short slices so
            // stopping the app does not wait 20 s for this thread.
            for (int s = 0; s < 200 && !stop->load(std::memory_order_relaxed); ++s) {
                std::this_thread::sleep_for(std::chrono::milliseconds(100));
            }
            if (stop->load(std::memory_order_relaxed)) {
                break;
            }
            i ^= 1;
            struct timespec ts;
            clock_gettime(CLOCK_REALTIME, &ts);
            const int64_t now_ns = int64_t(ts.tv_sec) * 1000000000LL + ts.tv_nsec;
            camera->set_digital_gain_reg(gains[i]);
            std::fprintf(f, "%lld,%d\n", static_cast<long long>(now_ns), gains[i]);
            std::fflush(f);
            std::cout << "latency-probe: gain -> " << gains[i] << std::endl;
        }
        std::fclose(f);
    }).detach();
}

bool wait_for_ptp_convergence(const std::shared_ptr<hololink::Hololink>& hololink,
    int32_t threshold_ns = 10000, int required_consecutive = 6, double timeout_s = 180.0)
{
    const auto deadline
        = std::chrono::steady_clock::now() + std::chrono::duration<double>(timeout_s);
    int consecutive = 0;
    while (consecutive < required_consecutive) {
        const auto offset_from_master_ns
            = static_cast<int32_t>(hololink->read_uint32(hololink::FPGA_PTP_OFM));
        if (std::abs(offset_from_master_ns) < threshold_ns) {
            consecutive++;
        } else {
            consecutive = 0;
        }
        if (std::chrono::steady_clock::now() > deadline) {
            std::cerr << "PTP offset-from-master did not converge below " << threshold_ns
                      << " ns within " << timeout_s << " s (last: " << offset_from_master_ns
                      << " ns); latency numbers may be offset." << std::endl;
            return false;
        }
        std::this_thread::sleep_for(std::chrono::milliseconds(500));
    }
    return true;
}
#endif // HAVE_HOLOLINK

void usage(const char* program)
{
    std::cout
        << "Usage: " << program << " [options]" << std::endl
        << "Options:" << std::endl
        << "  -h, --help                  display this information" << std::endl
        << "  --source=roce|v4l2          front-end: HSB/IMX274 (default) or USB webcam"
        << std::endl
        << "  --video-device=PATH         V4L2 device for --source v4l2 (default /dev/video0)"
        << std::endl
        << "  --video-width=N             V4L2 width (default 640; 0 = device default)" << std::endl
        << "  --video-height=N            V4L2 height (default 480; 0 = device default)"
        << std::endl
        << "  --video-format=FOURCC       V4L2 pixel format (default YUYV; e.g. MJPG)" << std::endl
        << "  --video-fps=F               V4L2 frame rate (default 30; 0 = device default)"
        << std::endl
        << "  --hololink=IP               IP address of the HSB (default 192.168.0.3)" << std::endl
        << "  --ibv-name=NAME             IBV device to use (default roceP4p3s0f1)" << std::endl
        << "  --ibv-port=N                IBV port (default 1)" << std::endl
        << "  --expander-configuration=N  I2C expander configuration (default 1)" << std::endl
        << "  --pattern=N|off             IMX274 test pattern (default 11; 'off' disables)" << std::endl
        << "  --frame-limit=N             frames to capture, 0 = unlimited (default 600)" << std::endl
        << "  --skip-reset                don't reset the HSB (fast restart; keeps PTP converged)"
        << std::endl
        << "  --camera-mode=N             0=3840x2160@60 RAW10, 1=1920x1080@60 RAW10,"
        << " 2=3840x2160@60 RAW12 (default 0)" << std::endl
        << "  --load                      enable the Depth Anything GPU-load branch" << std::endl
        << "  --show-camera               present a camera-view Holoviz window (needs X11)"
        << std::endl
        << "  --show-depth                present a depth-map Holoviz window (needs --load + X11)"
        << std::endl
        << "  --log-level=LEVEL           trace|debug|info|warn|error (default info)" << std::endl;
}

// One EBS configuration used by EVERY source (roce/coe/v4l2) so cross-device latency is a
// fair comparison, not an artifact of scheduler settings. The periodic dispatcher wake-up
// is gated to >=8 workers by default; we run 3, so a light/idle graph would otherwise lag
// ~2 frame periods until a busy op pumps it (observed on the Spark V4L2 baseline). These
// args re-enable prompt dispatch for a 3-worker graph. Verified: no regression on T7000/HSB.
} // anonymous namespace

int main(int argc, char** argv)
{
    std::string hololink_ip = "192.168.0.3";
    std::string ibv_name = "roceP4p3s0f1";
    uint32_t ibv_port = 1;
    int32_t expander_configuration = 1;
    int32_t pattern = 11;
    bool pattern_set = true;
    int64_t frame_limit = 600;
    bool skip_reset = false;
    int camera_mode_index = 0;
    bool enable_load = false;
    bool show_camera = false;
    bool show_depth = false;
    // Depth Anything V3 SMALL: Apache-2.0, and its ONNX export is genuinely dynamic-shape, so a
    // single engine covers every --ai-input-size. (DA2 needed one static engine per size.)
    std::string engine_path = "/work/models/da3_DA3-BASE_dgpu.engine";
    MetricsConfig metrics;
    holoscan::LogLevel log_level = holoscan::LogLevel::INFO;

    // Front-end selection. "roce" = HSB/IMX274 (default, needs HAVE_HOLOLINK);
    // "v4l2" = USB webcam via Holoscan's V4L2 op (the DGX Spark baseline).
    std::string source = "roce";
    // Which ingest to use, resolved at RUNTIME rather than baked in by an #ifdef. "auto" picks the
    // fastest the machine can actually do now, so cabling an RDMA NIC changes a config value
    // instead of requiring a rebuild.
    std::string transport = "auto";
    // Sample the FPGA PTP offset once a second into results/ptp_host<N>.csv, to tell
    // clock drift from real latency growth from PTP being knocked over. Off by default:
    // an unrequested device transaction per second is exactly the kind of thing that
    // quietly widens a tail and gets blamed on something else.
    bool ptp_monitor = false;
    // Step the sensor gain periodically and record when, so the frame the change
    // ARRIVES in gives true end-to-end latency -- independent of every timestamp.
    bool latency_probe = false;
    std::string scheduler_mode = "busypoll"; // busypoll (default) | simple  -- for A/B testing
    int scheduler_workers = 3; // EBS worker_thread_number (--workers); 1 = single-thread chain
    WorkloadConfig workload; // --critical-kernel / --bodies

    // Determinism knobs (Stage E), each independently toggleable at runtime via --knobs.
    // k1 = RT priority + CPU core isolation, k2 = scheduler thread pinning,
    // k3 = CUDA green context (SM partition), k4 = GPU-resident graph (bonus).
    // Defaults for cores/SMs are the risk-spike-validated values for the T7000 dGPU
    // (188 SMs; SM partitions must be multiples of 4). run_app.sh can override per host.
    bool knob_k1 = false, knob_k2 = false, knob_k3 = false, knob_k4 = false;
    int critical_core = 7, load_core = 9; // isolated cores for the critical vs load workers
    int dispatcher_core = 5;              // EBS dispatcher core (env-pinned; must not be a worker)
    int critical_sms = 16, load_sms = 168; // green-context SM split (dGPU: [16,168])
    std::string video_device = "/dev/video0";
    int32_t video_width = 640;
    int32_t video_height = 480;
    std::string video_format = "YUYV"; // fourcc; e.g. YUYV (uncompressed) or MJPG
    double video_fps = 30.0;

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
            return EXIT_SUCCESS;
        }
        if (c != 0) {
            usage(argv[0]);
            return EXIT_FAILURE;
        }
        const std::string name(long_options[option_index].name);
        try {
            if (name == "source") {
                source = argument;
            } else if (name == "transport") {
                transport = argument;
            } else if (name == "ptp-monitor") {
                ptp_monitor = true;
            } else if (name == "latency-probe") {
                latency_probe = true;
            } else if (name == "scheduler") {
                scheduler_mode = argument;
            } else if (name == "workers") {
                scheduler_workers = std::stoi(argument);
            } else if (name == "critical-kernel") {
                if ((argument != "off") && (argument != "roi") && (argument != "nbody")) {
                    std::cerr << "Invalid --critical-kernel " << argument
                              << " (expected off|roi|nbody)" << std::endl;
                    return EXIT_FAILURE;
                }
                workload.kernel = argument;
            } else if (name == "bodies") {
                workload.bodies = std::stoi(argument);
            } else if (name == "static-engine") {
                workload.dynamic_input_dims = false;
            } else if (name == "ai-input-size") {
                workload.ai_input_size = std::stoi(argument);
                if (workload.ai_input_size % 14 != 0) {
                    std::cerr << "Invalid --ai-input-size " << workload.ai_input_size
                              << ": must be a multiple of 14 (ViT patch size)" << std::endl;
                    return EXIT_FAILURE;
                }
            } else if (name == "no-result-sync") {
                metrics.result_sync = false;
            } else if (name == "knobs") {
                // comma-separated knob names (case-sensitive): e.g. --knobs=k1,k3. Selects which
                // determinism knobs configure_knobs() applies AND reports them in the .json sidecar
                // so the dashboard lights the K1..K4 tags. Empty/"none" => all knobs off.
                std::stringstream ss(argument);
                std::string tok;
                while (std::getline(ss, tok, ',')) {
                    if (tok == "k1") {
                        knob_k1 = true;
                    } else if (tok == "k2") {
                        knob_k2 = true;
                    } else if (tok == "k3") {
                        knob_k3 = true;
                    } else if (tok == "k4") {
                        knob_k4 = true;
                    } else if (!tok.empty() && (tok != "none")) {
                        std::cerr << "warning: unknown knob \"" << tok << "\" (expected k1..k4)"
                                  << std::endl;
                    }
                }
            } else if (name == "critical-core") {
                critical_core = std::stoi(argument);
            } else if (name == "load-core") {
                load_core = std::stoi(argument);
            } else if (name == "dispatcher-core") {
                dispatcher_core = std::stoi(argument);
            } else if (name == "critical-sms") {
                critical_sms = std::stoi(argument);
            } else if (name == "load-sms") {
                load_sms = std::stoi(argument);
            } else if (name == "video-device") {
                video_device = argument;
            } else if (name == "video-width") {
                video_width = std::stoi(argument);
            } else if (name == "video-height") {
                video_height = std::stoi(argument);
            } else if (name == "video-format") {
                video_format = argument;
            } else if (name == "video-fps") {
                video_fps = std::stod(argument);
            } else if (name == "hololink") {
                hololink_ip = argument;
            } else if (name == "ibv-name") {
                ibv_name = argument;
            } else if (name == "ibv-port") {
                ibv_port = std::stoul(argument);
            } else if (name == "expander-configuration") {
                expander_configuration = std::stoi(argument);
            } else if (name == "pattern") {
                if ((argument == "off") || (argument == "none")) {
                    pattern_set = false;
                } else {
                    pattern = std::stoi(argument);
                    pattern_set = true;
                }
            } else if (name == "frame-limit") {
                frame_limit = std::stoll(argument);
            } else if (name == "skip-reset") {
                skip_reset = true;
            } else if (name == "camera-mode") {
                camera_mode_index = std::stoi(argument);
            } else if (name == "load") {
                enable_load = true;
            } else if (name == "show-camera") {
                show_camera = true;
            } else if (name == "show-depth") {
                show_depth = true;
            } else if (name == "engine") {
                engine_path = argument;
            } else if (name == "metrics-dir") {
                metrics.metrics_dir = argument;
            } else if (name == "host-id") {
                metrics.host_id = std::stoll(argument);
            } else if (name == "gpu-target") {
                metrics.gpu_target = (argument == "igpu") ? 1 : 2;
            } else if (name == "log-level") {
                if (argument == "trace") {
                    log_level = holoscan::LogLevel::TRACE;
                } else if (argument == "debug") {
                    log_level = holoscan::LogLevel::DEBUG;
                } else if (argument == "info") {
                    log_level = holoscan::LogLevel::INFO;
                } else if (argument == "warn") {
                    log_level = holoscan::LogLevel::WARN;
                } else if (argument == "error") {
                    log_level = holoscan::LogLevel::ERROR;
                } else {
                    std::cerr << "Unhandled log level \"" << argument << "\"" << std::endl;
                    return EXIT_FAILURE;
                }
            }
        } catch (const std::exception& e) {
            std::cerr << "Invalid value for --" << name << ": " << e.what() << std::endl;
            return EXIT_FAILURE;
        }
    }
#ifdef HAVE_HOLOLINK
    if ((camera_mode_index < 0)
        || (camera_mode_index >= hololink::sensors::imx274_mode::IMX274_MODE_COUNT)) {
        std::cerr << "Invalid --camera-mode " << camera_mode_index << std::endl;
        return EXIT_FAILURE;
    }
    const auto camera_mode
        = static_cast<hololink::sensors::imx274_mode::Mode>(camera_mode_index);
#endif
    // The AI antagonist needs a TensorRT engine, and engines are GPU-architecture specific -- one
    // built for the T7000's dGPU is useless on the Thor iGPU or the GB10. When the file is simply
    // absent, InferenceOp fails parameter validation and takes the WHOLE APPLICATION down:
    //
    //   Error in Inference Operator ... Invalid file path: /work/models/da3_DA3-BASE_dgpu.engine
    //
    // That is how the Mini behaved -- it has no engine at all, so asking for the AI workload made
    // the app refuse to start rather than start without it, and the critical path (which needs no
    // engine and is the actual headline measurement) was lost along with it.
    //
    // The antagonist is optional by construction, so treat a missing engine as "cannot run the
    // antagonist" and carry on measuring, loudly. Silently continuing would be worse: the demo
    // would look like it was running under load when it was not.
    if (enable_load) {
        std::ifstream engine_probe(engine_path, std::ios::binary);
        if (!engine_probe.good()) {
            std::cerr << "\n*** AI workload DISABLED: no TensorRT engine at " << engine_path
                      << "\n*** Engines are GPU-architecture specific and must be built on (or "
                         "for) this machine."
                      << "\n*** Continuing with the critical path only -- the AI Workload chart "
                         "will stay empty.\n"
                      << std::endl;
            enable_load = false;
            show_depth = false;
        }
    }
    // The depth-map viz shows the Depth Anything output, which only exists on the load
    // branch; without --load there is nothing to display, so ignore --show-depth.
    if (show_depth && !enable_load) {
        std::cerr << "--show-depth requires --load (depth comes from the load branch); "
                     "ignoring --show-depth."
                  << std::endl;
        show_depth = false;
    }
    // Reflect load state into the knobs bitmask so the dashboard annotates it (b0=load).
    // Report the front-end and GPU this run ACTUALLY uses. These drive the dashboard's app graph
    // and row titles, and the HSB branch used to be hardcoded to roce/dgpu -- so the Mini, which
    // has neither an RDMA NIC nor a discrete GPU, drew a "ROCE receiver" box and titled its first
    // chart "sensor readout + HSB->RoCE transport". See src/common/platform_probe.hpp.
    // Ask the capture layer which ingest it will actually select, and record THAT.
    //
    // It has to be settled here rather than in compose(), because the .json sidecar the dashboard
    // reads is written before the graph is built. Constructing a source is side-effect-free -- only
    // compose() touches the camera or the channel -- so this asks the same factory the same
    // question the app will ask, against the same build on the same machine, and gets the same
    // answer. Replaces platform_probe's hsb_source_code(), which guessed from what was installed
    // rather than from what was chosen.
    if (source == "v4l2") {
        transport = "v4l2";
    }
    try {
        determinism_lab::CaptureConfig probe;
        probe.transport = transport;
        metrics.source = determinism_lab::make_capture_source(probe)->source_code();
    } catch (const std::exception& e) {
        std::cerr << "capture: " << e.what() << std::endl;
        return 1;
    }
    metrics.gpu_target = determinism_lab::gpu_target_code();
    if (enable_load) {
        metrics.knobs |= determinism_lab::kKnobLoad;
    }
    if (knob_k1) {
        metrics.knobs |= determinism_lab::kKnobK1;
    }
    if (knob_k2) {
        metrics.knobs |= determinism_lab::kKnobK2;
    }
    if (knob_k3) {
        metrics.knobs |= determinism_lab::kKnobK3;
    }
    if (knob_k4) {
        metrics.knobs |= determinism_lab::kKnobK4;
    }

    // Assemble the runtime knob configuration for Stage E. dev_id 0 because CUDA_VISIBLE_DEVICES
    // already selects the target GPU. have_rt_kernel gates K1 (RT) to a no-op on non-RT hosts.
    determinism_lab::KnobConfig knobs;
    knobs.k1_rt = knob_k1;
    knobs.k2_threads = knob_k2;
    knobs.k3_greenctx = knob_k3;
    knobs.k4_resident = knob_k4;
    knobs.critical_core = critical_core;
    knobs.load_core = load_core;
    knobs.dispatcher_core = dispatcher_core;
    knobs.critical_sms = critical_sms;
    knobs.load_sms = load_sms;
    knobs.dev_id = 0;
    {
        struct utsname un {};
        knobs.have_rt_kernel = (uname(&un) == 0)
            && (std::string(un.version).find("PREEMPT_RT") != std::string::npos);
    }
    // Each run gets its own timestamped file (+ JSON sidecar with the config) so runs
    // never mix; the Mac dashboard tails the newest. See dashboard/server/aggregator.py.
    if (!metrics.metrics_dir.empty()) {
        std::time_t now_t = std::time(nullptr);
        std::tm tm_buf {};
        localtime_r(&now_t, &tm_buf);
        char stamp[32];
        std::strftime(stamp, sizeof(stamp), "%Y%m%d_%H%M%S", &tm_buf);
        const std::string run_id = std::string("run_") + stamp + "_host"
            + std::to_string(metrics.host_id);
        metrics.metrics_file = metrics.metrics_dir + "/" + run_id + ".bin";
        const std::string sidecar = metrics.metrics_dir + "/" + run_id + ".json";
        if (std::FILE* j = std::fopen(sidecar.c_str(), "w")) {
            std::fprintf(j,
                "{\"run_id\":\"%s\",\"start_unix_s\":%lld,\"host_id\":%lld,\"source\":%lld,"
                "\"gpu_target\":%lld,\"knobs\":%lld,\"load\":%s,\"show_camera\":%s,"
                "\"show_depth\":%s,\"camera_mode\":%d,\"frame_limit\":%lld,"
                "\"kernel\":\"%s\",\"bodies\":%d,\"ai_input_size\":%d,\"wire_version\":%d}\n",
                run_id.c_str(), static_cast<long long>(now_t),
                static_cast<long long>(metrics.host_id), static_cast<long long>(metrics.source),
                static_cast<long long>(metrics.gpu_target), static_cast<long long>(metrics.knobs),
                enable_load ? "true" : "false", show_camera ? "true" : "false",
                show_depth ? "true" : "false", camera_mode_index,
                static_cast<long long>(frame_limit), workload.kernel.c_str(),
                static_cast<int>(workload.bodies), static_cast<int>(workload.ai_input_size),
                static_cast<int>(determinism_lab::kMetricsVersion));
            std::fclose(j);
        }
        std::cout << "metrics run: " << metrics.metrics_file << std::endl;
    }

    try {
        holoscan::set_log_level(log_level);

        // V4L2/USB baseline: no HSB, no PTP, no CUDA driver context needed (the
        // Holoscan ops use the CUDA runtime). Same measurement tail as the HSB path.
        if (source == "v4l2") {
            std::cout << "critical_under_load: source=v4l2 device=" << video_device << " "
                      << video_width << "x" << video_height << " " << video_format << " @"
                      << video_fps << "fps frame-limit=" << frame_limit << std::endl;
            auto application = holoscan::make_application<UsbBaselineApp>(video_device,
                video_width, video_height, video_format, static_cast<float>(video_fps),
                frame_limit, enable_load, engine_path, metrics, show_camera, show_depth, knobs, workload);
            // t1/t2 flow to InstrumentationOp through the app metadata dictionary.
            application->enable_metadata(true);
            determinism_lab::configure_scheduler(*application, scheduler_mode, scheduler_workers);
            // K1 (must precede run()). No-op unless k1 on; RT auto-degrades on the non-RT Spark.
            determinism_lab::apply_dispatcher_env(knobs);
            determinism_lab::apply_pm_qos(knobs);
            std::cout << "Calling run" << std::endl;
            application->run();
            return EXIT_SUCCESS;
        }

#ifdef HAVE_HOLOLINK
        std::cout << "critical_under_load: hololink=" << hololink_ip << " ibv=" << ibv_name
                  << " expander-configuration=" << expander_configuration
                  << " camera-mode=" << camera_mode_index << " frame-limit=" << frame_limit
                  << " pattern=" << (pattern_set ? std::to_string(pattern) : std::string("off"))
                  << std::endl;

        // Get a handle to the GPU (CUDA_VISIBLE_DEVICES selects the dGPU).
        CudaCheck(cuInit(0));
        int cu_device_ordinal = 0;
        CUdevice cu_device;
        CudaCheck(cuDeviceGet(&cu_device, cu_device_ordinal));
        CUcontext cu_context;
        CudaCheck(cuDevicePrimaryCtxRetain(&cu_context, cu_device));

        // Data source and camera.
        hololink::Metadata channel_metadata = hololink::Enumerator::find_channel(hololink_ip);
        hololink::DataChannel hololink_channel(channel_metadata);
        auto camera = std::make_shared<hololink::sensors::NativeImx274Sensor>(
            hololink_channel, expander_configuration);

        auto application = holoscan::make_application<CriticalUnderLoadApp>(cu_context,
            cu_device_ordinal, hololink_channel, ibv_name, ibv_port, camera, camera_mode,
            frame_limit, enable_load, engine_path, metrics, show_camera, show_depth, knobs,
            workload, transport);
        // t0/t1 flow to InstrumentationOp through the app metadata dictionary.
        application->enable_metadata(true);
        determinism_lab::configure_scheduler(*application, scheduler_mode, scheduler_workers);
        // K1 (must precede run(), which activates the graph + reads the dispatcher env).
        determinism_lab::apply_dispatcher_env(knobs);
        determinism_lab::apply_pm_qos(knobs);

        // Camera setup sequence, mirroring examples/imx274_player.cpp.
        std::shared_ptr<hololink::Hololink> hololink = hololink_channel.hololink();
        hololink->start();
        if (!skip_reset) {
            hololink->reset();
            // t0 comes from the FPGA's PTP clock; wait for it to lock so the
            // latency numbers are in the same time domain as the host clock
            // (mirrors examples/imx274_latency.py).
            std::cout << "Waiting for PTP sync." << std::endl;
            if (!hololink->ptp_synchronize()) {
                // PTP_SYNC_STAT reports only that the FPGA has SEEN sync messages recently, and
                // after a reset it can stay 0 even while the servo is in fact tracking. Observed
                // on this bench: a cold start failed here with PTP_SYNC_STAT=0x0 while
                // FPGA_PTP_OFM read -8 ns, i.e. locked to within nanoseconds. Throwing on the
                // status bit alone therefore refuses to start a perfectly synchronised rig -- and
                // from the dashboard that is an app which just will not launch.
                //
                // So fall back to the measurement that actually matters: the offset from master.
                const auto offset_ns
                    = static_cast<int32_t>(hololink->read_uint32(hololink::FPGA_PTP_OFM));
                // EXACTLY ZERO IS NOT "PERFECTLY LOCKED", IT IS "NO PTP AT ALL".
                //
                // This fallback used to accept |offset| < 100 us, which includes 0 -- and 0 is
                // what the register reads when the FPGA has no master and is not disciplining
                // anything. So the app read "no PTP whatsoever" as "locked to within 0 ns" and
                // started anyway, with a free-running bridge counter. Measured 2026-07-29: with
                // the only master stopped, SYNC_STAT=0x0 and OFM=0, and t0 came back as 25.8
                // seconds -- a counter running from reset, not a wall clock -- while this message
                // cheerfully reported the clock was tracking.
                //
                // A servo genuinely locked to nanoseconds dithers around zero; it does not sit
                // on it. Requiring a NON-ZERO offset costs nothing real and closes the hole.
                if (offset_ns != 0 && std::abs(offset_ns) < 100000) { // 100 us: far looser than
                                                    // the 10 us we converge to, but decisively
                                                    // "not garbage"
                    std::cout << "PTP_SYNC_STAT is clear, but offset-from-master is " << offset_ns
                              << " ns -- the clock is tracking; continuing." << std::endl;
                } else {
                    throw std::runtime_error(
                        "Failed to synchronize PTP (offset-from-master "
                        + std::to_string(offset_ns)
                        + " ns); is ptp4l running on the host?");
                }
            }
            // SYNC_STAT only reports that sync messages are seen; the FPGA servo
            // keeps converging for tens of seconds. Poll offset-from-master so t0
            // and the host clock really share a time domain before we measure.
            std::cout << "PTP sync messages seen; waiting for offset convergence." << std::endl;
            wait_for_ptp_convergence(hololink);
            std::cout << "PTP converged." << std::endl;
        } else {
            std::cout << "Skipping reset (fast restart); assuming PTP already converged."
                      << std::endl;
        }
        camera->setup_clock();
        camera->configure(camera_mode);
        camera->set_digital_gain_reg(4);
        if (pattern_set) {
            camera->test_pattern(static_cast<uint8_t>(pattern));
        }

        // Started AFTER PTP settles (or after a warm restart declines to wait), so the first
        // sample is the state the run actually begins in -- which is itself the interesting
        // number on a warm restart, where nothing re-checked the clock at all.
        auto ptp_stop = std::make_shared<std::atomic<bool>>(false);
        if (ptp_monitor) {
            const std::string ptp_csv
                = metrics.metrics_dir + "/ptp_host" + std::to_string(metrics.host_id) + ".csv";
            std::cout << "ptp-monitor: sampling FPGA offset-from-master 1 Hz -> " << ptp_csv
                      << std::endl;
            start_ptp_monitor(hololink, ptp_csv, ptp_stop);
        }
        if (latency_probe) {
            const std::string probe_csv
                = metrics.metrics_dir + "/probe_host" + std::to_string(metrics.host_id) + ".csv";
            std::cout << "latency-probe: stepping digital gain every 20 s -> " << probe_csv
                      << std::endl;
            start_latency_probe(camera, probe_csv, ptp_stop);
        }

        std::cout << "Calling run" << std::endl;
        application->run();
        ptp_stop->store(true, std::memory_order_relaxed);
        hololink->stop();

        CudaCheck(cuDevicePrimaryCtxRelease(cu_device));
#else
        std::cerr << "This build has no hololink support (built with HAVE_HOLOLINK=OFF); "
                     "use --source v4l2."
                  << std::endl;
        return EXIT_FAILURE;
#endif // HAVE_HOLOLINK
    } catch (std::exception& e) {
        std::cout << e.what() << std::endl;
        return -1;
    }

    return 0;
}
