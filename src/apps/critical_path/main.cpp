/*
 * critical_path: the Determinism Lab's measured pipeline, in one process.
 *
 *     capture (CaptureSource) -> PrepStampOp (tf) -> critical kernel -> InstrumentationOp (t2)
 *
 * with an optional Depth Anything branch contending for the same GPU and optional Holoviz
 * viewers adding graphics load. critical_path_distributed runs the SAME pipeline split across
 * processes; both report the same four spans, which is what makes the two topologies comparable.
 *
 * The name is the thing being measured: a latency-critical sensor-to-compute path. It was
 * `critical_under_load` until 2026-07-29, which described only the optional --load mode and so
 * was inaccurate for every run that did not enable it.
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

// HSB/IMX274 BRING-UP only (T7000/Mini) -- enumeration, the PTP registers and the sensor itself.
// Absent on the DGX Spark build (HAVE_HOLOLINK off). The receiver and CSI-converter headers that
// used to be here went with the ingest chain into src/capture; this file no longer names a single
// hololink OPERATOR, which is the clearest sign the front-end really did move out.
#ifdef HAVE_HOLOLINK
#include <hololink/core/hololink.hpp>
#include <hololink/core/logging.hpp>
#include <hololink/sensors/camera/imx274/native_imx274_sensor.hpp>

// Bring-up (CUDA context, enumeration, FPGA reset, PTP convergence, sensor configuration) is
// shared with critical_path_distributed. Only the two optional instrument threads below still touch hololink
// directly, and both do so through handles the session hands out.
#include "capture/bridge_bringup.hpp"
#endif

#include <holoscan/holoscan.hpp>
// Holoscan ops used by the load branch and the viewers, which run on every platform.
#include <holoscan/operators/bayer_demosaic/bayer_demosaic.hpp>
#include <holoscan/operators/format_converter/format_converter.hpp>
#include <holoscan/operators/holoviz/holoviz.hpp>
#include <holoscan/operators/inference/inference.hpp>

#include "knobs/knobs.hpp"

#include "apps/critical_path/options.hpp"
#include "common/metrics_wire.hpp"
#include "common/platform_probe.hpp"
#include "common/run_sidecar.hpp"
#include "operators/depth_colorize/depth_colorize.hpp"
#include "operators/instrumentation/instrumentation.hpp"
#include "operators/nbody/nbody.hpp"
#include "operators/ai_benchmark/ai_benchmark.hpp"
#include "capture/capture_source.hpp"
#include "operators/prep_stamp/prep_stamp.hpp"
#include "operators/roi_reduce/roi_reduce.hpp"

namespace {

// MetricsConfig and WorkloadConfig moved to options.hpp: they describe what was ASKED FOR, which
// is the option layer's subject, and keeping them next to the flags that set them means one place
// to look when adding a dial.
using determinism_lab::MetricsConfig;
using determinism_lab::WorkloadConfig;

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

/*
 * THE application. One class, every front-end.
 *
 * There used to be two: this one and UsbBaselineApp, ~220 lines that rebuilt the same graph for
 * the webcam. They were not two designs, they were one design copied -- and the copy is where the
 * defects lived, because a fix applied to one was not applied to the other. The webcam path spent
 * months with no PrepStampOp and no AiLatencyChannel purely because those were added HERE, so on
 * the Spark the Frame Preparation and AI Workload charts were blank while every other host filled
 * them in.
 *
 * The fork existed for exactly one reason: this class dereferenced `camera_` for frame geometry
 * and the sensor mode, and a webcam host has no camera object. With ingest behind CaptureSource
 * and geometry asked OF the source, that reason is gone -- so the two branches that genuinely
 * differ (whether a demosaic is needed, and how many format conversions reach the engine input)
 * are now two `if`s inside one graph, next to each other where the difference is legible.
 */
class CriticalUnderLoadApp : public holoscan::Application {
public:
    explicit CriticalUnderLoadApp(const determinism_lab::CaptureConfig& capture,
        int64_t frame_limit, bool enable_load,
        const std::string& engine_path, const MetricsConfig& metrics, bool show_camera,
        bool show_depth, const determinism_lab::KnobConfig& knobs, const WorkloadConfig& workload)
        : capture_cfg_(capture)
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
        // processor and a demosaic -- was duplicated in critical_path_distributed and partly again in
        // run_app.sh, and nearly every platform defect on this bench lived in one of those seams.
        //
        // The `#ifdef` is the part worth being glad to see go: it baked the transport choice into
        // the binary, so the Spark could not select RoCE when its ConnectX is finally cabled
        // without someone rebuilding. `transport` is a runtime string now; "auto" picks the
        // fastest ingest the machine can actually do right now.
        // WHAT to capture from came in through the constructor -- device handles, the transport
        // string, the camera and channel pointers on hosts that have them. Only the three things
        // that depend on the graph being built right now are filled in here. That split is what
        // lets main() decide "sensor bridge or webcam" without this class knowing which it got.
        determinism_lab::CaptureConfig cap_cfg = capture_cfg_;
        cap_cfg.stream = crit_stream;
        cap_cfg.condition = condition;
        cap_cfg.pool_blocks = kPoolBlocks;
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

        /*
         * The ONE thing the extra consumers have to know about the front-end.
         *
         * Whether a demosaic is needed is a property of the SOURCE, not of the host: the sensor
         * bridge tees corrected Bayer, so each consumer demosaics for itself; the webcam tees
         * RGBA, and running BayerDemosaicOp over that would interpret colour planes as a CFA and
         * produce confident garbage. bayer_format() < 0 is the source stating a fact only it
         * knows, rather than handing over a plausible phase for frames that have none.
         *
         * This flag, and the two `if`s it drives, are the entire remaining difference between the
         * front-ends inside this application -- and it is deliberately expressed as data about
         * the frames rather than as a host or transport name, so a new source gets the right
         * behaviour by describing itself honestly instead of by being added to a list here.
         */
        const bool frames_are_bayer = prep_bayer_format >= 0;
        const std::string& tee_port = capture_graph.tee_port;
        // Which tensor to pull out of the message at the tee. Every consumer below has to say
        // this explicitly: the two front-ends genuinely differ, and the operators' default of ""
        // silently matches only one of them.
        const std::string tee_tensor = capture->tee_tensor_name();

        // Optional camera-view Holoviz (--show-camera): a second consumer of the frame at the tee.
        // It used to run its own ImageProcessorOp, which -- since that operator works in place on
        // a shared buffer -- meant enabling the camera view silently corrupted the critical path's
        // pixels. It now consumes the shared correction read-only. Purpose is unchanged: put GPU
        // rendering load next to the critical path so we can measure whether rendering perturbs
        // it. Metadata is OFF on every op here so this fan-out never races the critical branch's
        // metadata merge.
        if (show_camera_) {
            auto holoviz_camera = make_operator<ops::HolovizOp>("holoviz_camera",
                Arg("headless", false), Arg("framebuffer_srgb", true),
                Arg("window_title", std::string("Determinism Lab -- Camera")));
            holoviz_camera->enable_metadata(false);

            if (frames_are_bayer) {
                const uint32_t rgba_components_per_pixel = 4;
                auto demosaic_camera_pool = make_resource<BlockMemoryPool>("demosaic_pool_camera",
                    1, // device memory
                    static_cast<uint64_t>(frame_w) * rgba_components_per_pixel * sizeof(uint16_t)
                        * frame_h,
                    kPoolBlocks);
                auto demosaic_camera = make_operator<ops::BayerDemosaicOp>("demosaic_camera",
                    Arg("pool", demosaic_camera_pool), Arg("in_tensor_name", tee_tensor),
                    Arg("generate_alpha", true), Arg("alpha_value", 65535),
                    Arg("bayer_grid_pos", int(prep_bayer_format)), Arg("interpolation_mode", 0));
                demosaic_camera->enable_metadata(false);

                add_flow(image_processor, demosaic_camera, { { tee_port, "receiver" } });
                add_flow(demosaic_camera, holoviz_camera, { { "transmitter", "receivers" } });
            } else {
                // Already RGBA: straight to the display, which is also what the webcam path did
                // before it was folded in here.
                add_flow(image_processor, holoviz_camera, { { tee_port, "receivers" } });
            }
        }

        // The load branch is scoped so the critical-branch thread pinning (K1/K2) below runs
        // whether or not the antagonist is enabled.
        if (enable_load_) {
        // GPU-load branch (Depth Anything): fan out the frame at the tee, run the heavy
        // transformer to create GPU contention, discard the result. Exists only to pressure the
        // shared GPU against the critical branch. It used to apply its own in-place
        // ImageProcessorOp to the shared buffer -- so merely enabling the antagonist changed the
        // pixels the critical path measured. It now consumes the shared correction read-only.
        //
        // Preprocess to the engine input (RGB NxN float32 in [0,1], matching the holohub
        // depth_anything_v2 app; NO ImageNet mean/std). HOW MANY STAGES that takes depends on
        // what the tee hands over, and this is the second and last place the front-end shows
        // through. Extra GPU work is harmless -- even helpful -- for an antagonist whose output
        // is discarded; the critical branch is what we measure.
        //
        // Final stage, shared by both front-ends: reaches float32 and names the tensor the engine
        // binds to. Resize only works on 8-bit data, so it happens here (as in holohub) rather
        // than on 16-bit input.
        //
        // Its input tensor name depends on whether it is the ENTRY of the chain or the tail of
        // one: entering from the tee it must ask for the tee's tensor, but behind fc2_load it
        // reads that operator's unnamed output.
        auto format_converter_load = make_operator<ops::FormatConverterOp>("fc3_load",
            Arg("in_dtype", std::string("rgba8888")),
            Arg("in_tensor_name", frames_are_bayer ? std::string("") : tee_tensor),
            Arg("out_tensor_name", std::string("preprocessed")),
            Arg("out_dtype", std::string("float32")), Arg("resize_width", workload_.ai_input_size),
            Arg("resize_height", workload_.ai_input_size), Arg("scale_min", 0.0F), Arg("scale_max", 1.0F),
            Arg("out_channel_order", std::vector<int>{ 0, 1, 2 }),
            Arg("pool", make_resource<UnboundedAllocator>("fc3_pool_load")), load_stream);

        // The whole preprocessing chain, and where the frame enters it. Collected rather than
        // named inline because K1/K2 pin these and the metadata-off loop below walks them: both
        // used a hand-written list, which is exactly the sort of thing that goes stale when a
        // stage is added on one front-end and not the other.
        std::vector<std::shared_ptr<Operator>> preprocess;
        std::shared_ptr<Operator> preprocess_entry;
        std::string preprocess_entry_port;

        if (frames_are_bayer) {
            // Corrected Bayer: demosaic, then walk RGBA16 -> RGB888 -> RGBA8888, because
            // FormatConverter can only reach float32 from 8-bit RGBA.
            const uint32_t rgba_components_per_pixel = 4;
            auto demosaic_pool = make_resource<BlockMemoryPool>("demosaic_pool_load",
                1, // device memory
                static_cast<uint64_t>(frame_w) * rgba_components_per_pixel * sizeof(uint16_t)
                    * frame_h,
                kPoolBlocks);
            auto demosaic_load = make_operator<ops::BayerDemosaicOp>("demosaic_load",
                Arg("pool", demosaic_pool), Arg("in_tensor_name", tee_tensor),
                Arg("generate_alpha", true), Arg("alpha_value", 65535),
                Arg("bayer_grid_pos", int(prep_bayer_format)), Arg("interpolation_mode", 0),
                load_stream);
            auto fc1 = make_operator<ops::FormatConverterOp>("fc1_load",
                Arg("in_dtype", std::string("rgba16161616")),
                Arg("out_dtype", std::string("rgb888")),
                Arg("pool", make_resource<UnboundedAllocator>("fc1_pool_load")), load_stream);
            auto fc2 = make_operator<ops::FormatConverterOp>("fc2_load",
                Arg("in_dtype", std::string("rgb888")), Arg("out_dtype", std::string("rgba8888")),
                Arg("pool", make_resource<UnboundedAllocator>("fc2_pool_load")), load_stream);

            add_flow(demosaic_load, fc1, { { "transmitter", "source_video" } });
            add_flow(fc1, fc2, { { "tensor", "source_video" } });
            add_flow(fc2, format_converter_load, { { "tensor", "source_video" } });

            preprocess = { demosaic_load, fc1, fc2, format_converter_load };
            preprocess_entry = demosaic_load;
            preprocess_entry_port = "receiver";
        } else {
            // Already RGBA8888: the shared final stage is the entire chain.
            preprocess = { format_converter_load };
            preprocess_entry = format_converter_load;
            preprocess_entry_port = "source_video";
        }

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
        // never shares the critical branch's thread). Whatever the chain turned out to be, plus
        // the engine.
        load_ops = preprocess;
        load_ops.push_back(std::static_pointer_cast<Operator>(da_inference));

        // The load branch is a discard-output antagonist that needs no frame metadata.
        // With app metadata enabled + fan-out + the multithreaded scheduler, having a
        // SECOND branch merge the ingest chain's metadata concurrently races in
        // MetadataDictionary::update and intermittently segfaults. Disabling metadata on
        // the load-branch ops removes that second consumer while the critical branch keeps
        // metadata (needed for PTP timestamps after the HSB FPGA reflash).
        for (auto& op : load_ops) {
            op->enable_metadata(false);
        }

        auto ai_stamp = make_operator<determinism_lab::AiStampOp>(
            "ai_stamp", Arg("channel", ai_channel));
        ai_stamp->enable_metadata(false);
        add_flow(image_processor, ai_stamp, { { tee_port, "input" } });
        add_flow(ai_stamp, preprocess_entry, { { "output", preprocess_entry_port } });
        add_flow(format_converter_load, da_inference, { { "tensor", "receivers" } });

        // AiBenchmarkOp consumes the inference output, syncs the stream and publishes the AI
        // branch's end-to-end latency (the fourth measurement) before dropping it. It is created
        // UNCONDITIONALLY: it used to live in the else-branch below, so enabling --show-depth
        // removed it from the graph entirely and nothing closed the ai_ns span -- the AI Workload
        // chart went blank on every machine the moment the depth viewer was turned on.
        // With the viewer on it simply becomes a second consumer of the same output, which is
        // what critical_path_distributed's ai role already does, and which keeps the measurement point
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
    // Everything ingest-specific, in ONE member instead of the eight that used to be here --
    // seven of which (CUcontext, device ordinal, DataChannel&, ibv name/port, camera, camera mode)
    // were hololink types, which is what forced this whole class inside `#ifdef HAVE_HOLOLINK`
    // and therefore out of reach of the webcam host that had to reimplement it.
    const determinism_lab::CaptureConfig capture_cfg_;
    const int64_t frame_limit_;
    const bool enable_load_ = false;
    const std::string engine_path_;
    const MetricsConfig metrics_;
    const bool show_camera_ = false;
    const bool show_depth_ = false;
    const determinism_lab::KnobConfig knobs_;
    const WorkloadConfig workload_;
};

// The sensor-bridge bring-up helpers below still need hololink -- they talk to FPGA registers and
// to the IMX274 directly, which is not something a webcam host can or should compile. The
// APPLICATION no longer sits inside this guard, though, which is the point: what needs hololink
// is now the bring-up, not the graph.
#ifdef HAVE_HOLOLINK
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

#endif // HAVE_HOLOLINK

// One EBS configuration used by EVERY source (roce/coe/v4l2) so cross-device latency is a
// fair comparison, not an artifact of scheduler settings. The periodic dispatcher wake-up
// is gated to >=8 workers by default; we run 3, so a light/idle graph would otherwise lag
// ~2 frame periods until a busy op pumps it (observed on the Spark V4L2 baseline). These
// args re-enable prompt dispatch for a 3-worker graph. Verified: no regression on T7000/HSB.
} // anonymous namespace

int main(int argc, char** argv)
{
    // ---- 1. OPTION PARSING -------------------------------------------------------------------
    // The flag surface, the getopt table and the cross-checks that need the whole picture all
    // live in options.cpp. It is this app's contract with run_app.sh, the dashboard and
    // smoke_test.py, and it is worth being readable on its own rather than as 300 lines in the
    // middle of a function that also retains CUDA contexts.
    determinism_lab::Options o;
    switch (determinism_lab::parse_options(argc, argv, o)) {
    case determinism_lab::ParseOutcome::Exit:
        return EXIT_SUCCESS;
    case determinism_lab::ParseOutcome::Failure:
        return EXIT_FAILURE;
    case determinism_lab::ParseOutcome::Run:
        break;
    }
    // ---- 2. WHAT THIS RUN IS -----------------------------------------------------------------
    // Report the front-end and GPU this run ACTUALLY uses. These drive the dashboard's app graph
    // and row titles, and the HSB branch used to be hardcoded to roce/dgpu -- so the Mini, which
    // has neither an RDMA NIC nor a discrete GPU, drew a "ROCE receiver" box and titled its first
    // chart "sensor readout + HSB->RoCE transport".
    //
    // It has to be settled here rather than in compose(), because the .json sidecar the dashboard
    // reads is written before the graph is built. Constructing a source is side-effect-free --
    // only compose() touches the camera or the channel -- so this asks the same factory the same
    // question the app will ask, against the same build on the same machine, and gets the same
    // answer.
    try {
        determinism_lab::CaptureConfig probe;
        probe.transport = o.transport;
        o.metrics.source = determinism_lab::make_capture_source(probe)->source_code();
    } catch (const std::exception& e) {
        std::cerr << "capture: " << e.what() << std::endl;
        return EXIT_FAILURE;
    }
    o.metrics.gpu_target = determinism_lab::gpu_target_code();
    // Reflect load state into the knobs bitmask so the dashboard annotates it (b0=load).
    if (o.enable_load) {
        o.metrics.knobs |= determinism_lab::kKnobLoad;
    }
    if (o.knob_k1) {
        o.metrics.knobs |= determinism_lab::kKnobK1;
    }
    if (o.knob_k2) {
        o.metrics.knobs |= determinism_lab::kKnobK2;
    }
    if (o.knob_k3) {
        o.metrics.knobs |= determinism_lab::kKnobK3;
    }
    if (o.knob_k4) {
        o.metrics.knobs |= determinism_lab::kKnobK4;
    }

    // Assemble the runtime knob configuration for Stage E. dev_id 0 because CUDA_VISIBLE_DEVICES
    // already selects the target GPU. have_rt_kernel gates K1 (RT) to a no-op on non-RT hosts.
    determinism_lab::KnobConfig knobs;
    knobs.k1_rt = o.knob_k1;
    knobs.k2_threads = o.knob_k2;
    knobs.k3_greenctx = o.knob_k3;
    knobs.k4_resident = o.knob_k4;
    knobs.critical_core = o.critical_core;
    knobs.load_core = o.load_core;
    knobs.dispatcher_core = o.dispatcher_core;
    knobs.critical_sms = o.critical_sms;
    knobs.load_sms = o.load_sms;
    knobs.dev_id = 0;
    {
        struct utsname un {};
        knobs.have_rt_kernel = (uname(&un) == 0)
            && (std::string(un.version).find("PREEMPT_RT") != std::string::npos);
    }
    // Each run gets its own timestamped file (+ JSON sidecar with the config) so runs never mix;
    // the Mac dashboard tails the newest. See dashboard/server/aggregator.py.
    {
        determinism_lab::RunDescription run;
        run.host_id = o.metrics.host_id;
        run.source = o.metrics.source;
        run.gpu_target = o.metrics.gpu_target;
        run.knobs = o.metrics.knobs;
        run.load = o.enable_load;
        run.show_camera = o.show_camera;
        run.show_depth = o.show_depth;
        run.distributed = false;
        run.camera_mode = o.camera_mode_index;
        run.frame_limit = o.frame_limit;
        run.kernel = o.workload.kernel;
        run.bodies = o.workload.bodies;
        run.ai_input_size = o.workload.ai_input_size;
        o.metrics.metrics_file = determinism_lab::write_run_sidecar(o.metrics.metrics_dir, run);
    }

    try {
        holoscan::set_log_level(o.log_level);

        // Everything the capture layer needs, settled ONCE. The sensor-bridge fields stay null on
        // a webcam host -- HsbSource is simply never constructed there -- which is what lets a
        // single application class serve both front-ends. The two used to diverge here, into two
        // app classes with two graphs that then drifted apart.
        determinism_lab::CaptureConfig capture_cfg;
        capture_cfg.transport = o.transport;
        capture_cfg.video_device = o.video_device;
        capture_cfg.video_width = o.video_width;
        capture_cfg.video_height = o.video_height;
        capture_cfg.video_fps = static_cast<float>(o.video_fps);
        capture_cfg.video_format = o.video_format;
        capture_cfg.ibv_name = o.ibv_name;
        capture_cfg.ibv_port = o.ibv_port;
        capture_cfg.camera_mode = o.camera_mode_index;

        // Does this run need the sensor bridge brought up? Asked once, here. The webcam path needs
        // no CUDA DRIVER context (the Holoscan ops use the runtime API), no PTP and no FPGA -- and
        // that difference is about BRING-UP, not about the measurement graph, which is why it now
        // lives in main() instead of in a second application.
        const bool needs_bridge = (o.transport != "v4l2");
        if (!needs_bridge) {
            std::cout << "critical_path: source=v4l2 device=" << o.video_device << " "
                      << o.video_width << "x" << o.video_height << " " << o.video_format << " @"
                      << o.video_fps << "fps frame-limit=" << o.frame_limit << std::endl;
        }

#ifndef HAVE_HOLOLINK
        if (needs_bridge) {
            std::cerr << "This build has no hololink support (built with HAVE_HOLOLINK=OFF); "
                         "use --source v4l2."
                      << std::endl;
            return EXIT_FAILURE;
        }
#else
        // Outlives the application, which holds raw pointers into it through CaptureConfig. Null
        // on the webcam path, where there is no bridge to bring up.
        std::unique_ptr<determinism_lab::BridgeSession> bridge;
        auto ptp_stop = std::make_shared<std::atomic<bool>>(false);

        if (needs_bridge) {
            std::cout << "critical_path: hololink=" << o.hololink_ip << " ibv=" << o.ibv_name
                      << " expander-configuration=" << o.expander_configuration
                      << " camera-mode=" << o.camera_mode_index
                      << " frame-limit=" << o.frame_limit << " pattern="
                      << (o.pattern_set ? std::to_string(o.pattern) : std::string("off"))
                      << std::endl;

            // ---- 3. DEVICE BRING-UP --------------------------------------------------------
            // CUDA context, enumeration, FPGA reset, PTP convergence, sensor configuration.
            // Shared with critical_path_distributed, which used to carry its own copy -- and whose copy never
            // received the "OFM == 0 means no PTP at all" fix, so the distributed topology would
            // start against a free-running bridge. See capture/bridge_bringup.hpp.
            determinism_lab::BridgeOptions bridge_opts;
            bridge_opts.hololink_ip = o.hololink_ip;
            bridge_opts.expander_configuration = o.expander_configuration;
            bridge_opts.camera_mode = o.camera_mode_index;
            bridge_opts.skip_reset = o.skip_reset;
            bridge_opts.pattern = o.pattern_set ? o.pattern : -1;
            bridge = determinism_lab::bring_up_bridge(bridge_opts);

            capture_cfg.cuda_context = bridge->cuda_context();
            capture_cfg.cuda_device_ordinal = bridge->cuda_device_ordinal();
            capture_cfg.channel = bridge->channel();
            capture_cfg.camera = bridge->camera();
        }
#endif // HAVE_HOLOLINK

        // ---- 4. APP CONSTRUCTION -------------------------------------------------------------
        auto application = holoscan::make_application<CriticalUnderLoadApp>(capture_cfg,
            o.frame_limit, o.enable_load, o.engine_path, o.metrics, o.show_camera, o.show_depth,
            knobs, o.workload);
        // t0/t1 flow to InstrumentationOp through the app metadata dictionary.
        application->enable_metadata(true);
        determinism_lab::configure_scheduler(*application, o.scheduler_mode, o.scheduler_workers);
        // K1 (must precede run(), which activates the graph + reads the dispatcher env). No-op
        // unless k1 is on; RT auto-degrades on a non-RT kernel such as the Spark's.
        determinism_lab::apply_dispatcher_env(knobs);
        determinism_lab::apply_pm_qos(knobs);

#ifdef HAVE_HOLOLINK
        // Optional instruments, started AFTER PTP settles (or after a warm restart declines to
        // wait), so the first sample is the state the run actually begins in -- which is itself
        // the interesting number on a warm restart, where nothing re-checked the clock at all.
        if (bridge) {
            if (o.ptp_monitor) {
                const std::string ptp_csv = o.metrics.metrics_dir + "/ptp_host"
                    + std::to_string(o.metrics.host_id) + ".csv";
                std::cout << "ptp-monitor: sampling FPGA offset-from-master 1 Hz -> " << ptp_csv
                          << std::endl;
                start_ptp_monitor(bridge->hololink(), ptp_csv, ptp_stop);
            }
            if (o.latency_probe) {
                const std::string probe_csv = o.metrics.metrics_dir + "/probe_host"
                    + std::to_string(o.metrics.host_id) + ".csv";
                std::cout << "latency-probe: stepping digital gain every 20 s -> " << probe_csv
                          << std::endl;
                start_latency_probe(bridge->camera_shared(), probe_csv, ptp_stop);
            }
        }
#endif // HAVE_HOLOLINK

        std::cout << "Calling run" << std::endl;
        application->run();

#ifdef HAVE_HOLOLINK
        // Stop the instrument threads before the session goes away underneath them. The bridge
        // itself (Hololink session + CUDA primary context) is released by ~BridgeSession.
        ptp_stop->store(true, std::memory_order_relaxed);
        if (bridge) {
            bridge->stop();
        }
#endif // HAVE_HOLOLINK
    } catch (std::exception& e) {
        std::cout << e.what() << std::endl;
        return -1;
    }

    return 0;
}
