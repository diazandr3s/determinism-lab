/*
 * critical_path: the Determinism Lab's measured pipeline, in one process.
 *
 *     capture (CaptureSource) -> PrepStampOp (tf) -> critical kernel -> InstrumentationOp (t2)
 *
 * with an optional Depth Anything branch contending for the same GPU and optional Holoviz
 * viewers adding graphics load. critical_path_distributed runs the same critical pipeline split
 * across processes. Both report the same t1->t2 Critical Host Path contract and asynchronous
 * component diagnostics. Their AI entry boundaries differ, so AI is qualified per topology.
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
#include <stdexcept>
#include <string>
#include <thread>
#include <utility>
#include <vector>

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
#include "common/synthetic_contract.hpp"
#include "operators/depth_colorize/depth_colorize.hpp"
#include "operators/instrumentation/instrumentation.hpp"
#include "operators/nbody/nbody.hpp"
#include "operators/ai_benchmark/ai_benchmark.hpp"
#include "operators/branch_flow/branch_flow.hpp"
#include "capture/capture_source.hpp"
// Only for resolve_sim_geometry(), so the startup line can print the geometry that --sim-bytes
// actually produced rather than the one that was asked for.
#include "capture/synthetic_source.hpp"
#include "workload/gpu_workload.hpp"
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
 * the Spark the preparation-enqueue and AI accepted-work charts were blank while every other host filled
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

        // K3: green-context SM partitions. Pools are null only when K3 is off; a requested but
        // unsupported/unrealizable partition fails before recording. When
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
        auto frame_prep_timing =
            make_resource<determinism_lab::FramePrepTimingPool>("frame_prep_timing");
        cap_cfg.frame_prep_timing = frame_prep_timing;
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
        // Shared only by the AI branch's entry/exit stamps. AI timing is written to its own
        // stream; it is asynchronous to critical completion and must never be copied into an
        // unrelated critical record as an unkeyed "latest" value.
        auto ai_channel = make_resource<determinism_lab::AiLatencyChannel>("ai_channel");
        auto instrumentation_operator = make_operator<determinism_lab::InstrumentationOp>(
            "instrumentation", Arg("record_capacity", record_capacity),
            Arg("print_every", int64_t { 60 }), Arg("metrics_file", metrics_.metrics_file),
            Arg("result_sync", metrics_.result_sync), Arg("timing", frame_prep_timing));

        // FRAME PREPARATION stays on the measured t1->t2 host path. PrepStampOp marks the host
        // handoff after asynchronous work is enqueued; it does not prove demosaic completion.
        // Therefore t1->tf and tf->t2 are diagnostic components (the latter may contain pending
        // preparation plus the kernel), while their complete t1->t2 path is the comparison and
        // deadline measurement.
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
        auto prep_stamp = make_operator<determinism_lab::PrepStampOp>("prep_stamp",
            Arg("timing", frame_prep_timing), crit_stream);

        // Ingest is already wired internally; the app only has to say where the measured spine
        // begins. Everything from here down -- PrepStampOp (tf), the critical kernel,
        // InstrumentationOp -- is identical on every platform, which is what makes the
        // cross-platform comparison mean anything.
        std::shared_ptr<Operator> critical_ingress = capture_graph.prepared;
        std::string critical_ingress_port = capture_graph.prepared_port;
        std::shared_ptr<determinism_lab::BranchFlowGateOp> critical_flow_gate;
        if (knobs_.critical_flow != "backpressure") {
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
            add_flow(critical_op, instrumentation_operator, { { "output", "input" } });
        } else {
            // "off": measure the bare critical host path with no selected workload operator.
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
        if (critical_flow_gate) {
            critical_ops.push_back(std::static_pointer_cast<Operator>(critical_flow_gate));
        }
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
        // THE ANTAGONIST: fan out the frame at the tee, burn GPU, discard the result. It exists
        // only to pressure the shared GPU against the critical branch.
        //
        // Which model, and the whole preprocessing chain it needs, now live behind GpuWorkload
        // (src/workload/gpu_workload.hpp). They used to be ~90 lines here and another copy in
        // critical_path_distributed's AiApp -- two graphs to edit to change one antagonist, which
        // is the shape that has produced this project's worst defects.
        //
        // Note it consumes the tee read-only. It used to apply its own in-place ImageProcessorOp
        // to the shared buffer, so merely enabling the antagonist changed the pixels the critical
        // path measured.
        determinism_lab::GpuWorkloadConfig wl_cfg;
        wl_cfg.stream = load_stream;
        wl_cfg.pool_blocks = kPoolBlocks;
        wl_cfg.frame_width = frame_w;
        wl_cfg.frame_height = frame_h;
        wl_cfg.bayer_format = prep_bayer_format;
        wl_cfg.tee_tensor = tee_tensor;
        wl_cfg.engine_path = engine_path_;
        wl_cfg.input_size = workload_.ai_input_size;
        wl_cfg.dynamic_input_dims = workload_.dynamic_input_dims;
        auto gpu_workload = determinism_lab::make_gpu_workload(wl_cfg);
        const auto wl = gpu_workload->compose(*this);
        std::cout << "workload: " << gpu_workload->description() << std::endl;

        // K1/K2 pin these to a separate worker/core so the antagonist never shares the critical
        // branch's thread. The list comes from the workload rather than being written out here:
        // which stages exist depends on the front-end, so a hand-maintained list goes stale.
        load_ops = wl.operators;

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
        std::shared_ptr<Operator> ai_ingress = image_processor;
        std::string ai_ingress_port = tee_port;
        std::shared_ptr<determinism_lab::BranchFlowGateOp> ai_flow_gate;
        if (knobs_.load_flow != "backpressure") {
            ai_flow_gate = make_operator<determinism_lab::BranchFlowGateOp>("ai_flow_gate");
            ai_flow_gate->enable_metadata(false);
            add_flow(ai_ingress, ai_flow_gate, { { ai_ingress_port, "input" } });
            ai_ingress = ai_flow_gate;
            ai_ingress_port = "output";
            load_ops.push_back(std::static_pointer_cast<Operator>(ai_flow_gate));
        }
        add_flow(ai_ingress, ai_stamp, { { ai_ingress_port, "input" } });
        add_flow(ai_stamp, wl.entry, { { "output", wl.entry_port } });

        // AiBenchmarkOp consumes the inference output, syncs the stream and publishes the AI
        // branch's topology-local accepted-work latency before dropping it. It is created
        // UNCONDITIONALLY: it used to live in the else-branch below, so enabling --show-depth
        // removed it from the graph entirely and nothing closed the ai_ns span -- the AI Workload
        // chart went blank on every machine the moment the depth viewer was turned on.
        // With the viewer on it simply becomes a second consumer of the same output, which is
        // what critical_path_distributed's ai role already does, and which keeps the measurement point
        // identical either way (terminal consumer, same stream sync, both cases).
        const std::string ai_metrics_file = metrics_.metrics_dir.empty()
            ? std::string {}
            : metrics_.metrics_dir + "/ai_host" + std::to_string(metrics_.host_id) + ".bin";
        auto ai_bench = make_operator<determinism_lab::AiBenchmarkOp>("ai_benchmark",
            Arg("channel", ai_channel), Arg("print_every", int64_t { 300 }),
            Arg("metrics_file", ai_metrics_file));
        ai_bench->enable_metadata(false);
        // K2 owns the complete non-graphics AI branch, including both measurement endpoints.
        // Leaving these two on shared scheduler workers would make the sidecar's load-core claim
        // only partially true and allow stamp/finish dispatch jitter into the AI duration.
        load_ops.push_back(std::static_pointer_cast<Operator>(ai_stamp));
        load_ops.push_back(std::static_pointer_cast<Operator>(ai_bench));
        add_flow(wl.result, ai_bench, { { wl.result_port, "input" } });

        if (show_depth_) {
            // Optional depth-map Holoviz (--show-depth, requires --load): route the Depth
            // Anything output to a colorize op that min-max normalizes the 1x518x518 float32
            // depth to an RGBA8888 grayscale image, then present it. This adds a SECOND
            // Holoviz (GPU graphics load) alongside the camera view. Metadata OFF on all ops
            // (they sit on the metadata-off load branch downstream of the workload).
            auto depth_colorize = make_operator<determinism_lab::DepthColorizeOp>("depth_colorize");
            auto holoviz_depth = make_operator<ops::HolovizOp>("holoviz_depth",
                Arg("headless", false), Arg("framebuffer_srgb", true),
                Arg("window_title", std::string("Determinism Lab -- Depth")));
            for (auto& op : { std::static_pointer_cast<holoscan::Operator>(depth_colorize),
                     std::static_pointer_cast<holoscan::Operator>(holoviz_depth) }) {
                op->enable_metadata(false);
            }
            add_flow(wl.result, depth_colorize, { { wl.result_port, "input" } });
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
struct InstrumentFileCloser {
    void operator()(std::FILE* file) const noexcept
    {
        if (file != nullptr) {
            std::fclose(file);
        }
    }
};

using InstrumentFile = std::unique_ptr<std::FILE, InstrumentFileCloser>;

InstrumentFile open_instrument_file(
    const std::string& label, const std::string& path, const char* header)
{
    InstrumentFile file(std::fopen(path.c_str(), "a"));
    if (!file) {
        throw std::runtime_error(label + ": cannot open " + path);
    }
    if (std::fseek(file.get(), 0, SEEK_END) != 0) {
        throw std::runtime_error(label + ": cannot seek " + path);
    }
    const long size = std::ftell(file.get());
    if (size < 0) {
        throw std::runtime_error(label + ": cannot inspect " + path);
    }
    if (size == 0 && std::fprintf(file.get(), "%s\n", header) < 0) {
        throw std::runtime_error(label + ": cannot write header to " + path);
    }
    if (std::fflush(file.get()) != 0) {
        throw std::runtime_error(label + ": cannot flush " + path);
    }
    return file;
}

// Own every optional instrument thread. Destruction sets the shared stop signal and joins before
// BridgeSession is destroyed, including exception paths during graph construction or run().
class InstrumentThreads {
public:
    InstrumentThreads()
        : stop_(std::make_shared<std::atomic<bool>>(false))
    {
        threads_.reserve(2);
    }

    InstrumentThreads(const InstrumentThreads&) = delete;
    InstrumentThreads& operator=(const InstrumentThreads&) = delete;

    ~InstrumentThreads() { stop_and_join(); }

    std::shared_ptr<std::atomic<bool>> stop_signal() const { return stop_; }

    void add(std::thread thread) { threads_.push_back(std::move(thread)); }

    void stop_and_join() noexcept
    {
        stop_->store(true, std::memory_order_relaxed);
        for (auto& thread : threads_) {
            if (thread.joinable()) {
                thread.join();
            }
        }
        threads_.clear();
    }

private:
    std::shared_ptr<std::atomic<bool>> stop_;
    std::vector<std::thread> threads_;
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
std::thread start_ptp_monitor(const std::shared_ptr<hololink::Hololink>& hololink,
    const std::string& path, std::shared_ptr<std::atomic<bool>> stop)
{
    auto file = open_instrument_file("ptp-monitor", path, "host_unix_ns,ofm_ns");
    return std::thread([hololink, stop, file = std::move(file)] {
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
                std::fprintf(file.get(), "%lld,%d\n", static_cast<long long>(now_ns), ofm);
                std::fflush(file.get());
            } catch (const std::exception& e) {
                std::fprintf(file.get(), "%lld,NaN\n", static_cast<long long>(now_ns));
                std::fflush(file.get());
                std::cerr << "ptp-monitor: read failed (" << e.what() << "); continuing"
                          << std::endl;
            }
            std::this_thread::sleep_for(std::chrono::seconds(1));
        }
    });
}

/*
 * Estimate an independent physical-response bound by changing something at the sensor and finding
 * the first frame whose pixels clearly respond. This is the software equivalent of waving a hand
 * in front of the lens, automated and repeatable.
 *
 * The host-time delay from gain write to detected image change can distinguish prompt response
 * from gross multi-frame buffering without relying on the HSB t0 stamp. It is not exact
 * photon-to-memory latency: register actuation, exposure scheduling, threshold detection,
 * transport, and the host receiver observation are all inside the bound.
 *
 * Step the digital gain at a known host time and watch roi_mean, which InstrumentationOp already
 * records for every frame. Then:
 *
 *     change appears ~1-3 frames later   -> gross hundreds-of-ms buffering is inconsistent
 *     change appears ~40 frames later    -> investigate buffering and sensor actuation
 *
 * A large separation is diagnostically useful, but the analysis deliberately reports a response
 * bound rather than assigning the delay to a particular physical segment.
 */
std::thread start_latency_probe(
    const std::shared_ptr<hololink::sensors::NativeImx274Sensor>& camera,
    const std::string& path, std::shared_ptr<std::atomic<bool>> stop)
{
    auto file = open_instrument_file("latency-probe", path, "host_unix_ns,gain");
    return std::thread([camera, stop, file = std::move(file)] {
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
            try {
                camera->set_digital_gain_reg(gains[i]);
                std::fprintf(file.get(), "%lld,%d\n", static_cast<long long>(now_ns), gains[i]);
                std::fflush(file.get());
                std::cout << "latency-probe: gain -> " << gains[i] << std::endl;
            } catch (const std::exception& e) {
                // Like the PTP sampler, this diagnostic must never terminate the benchmark when
                // the bridge control channel is momentarily busy.
                std::cerr << "latency-probe: sensor update failed (" << e.what()
                          << "); continuing" << std::endl;
            }
        }
    });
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
    // labctl's evidence validator, and it is worth being readable on its own rather than as 300 lines in the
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
        probe.ibv_name = o.ibv_name;
        probe.ibv_port = o.ibv_port;
        // The synthetic source VALIDATES its transport name in its constructor, so the probe has
        // to carry it: otherwise a typo in --sim-transport would pass here against the default and
        // then fail at graph activation, after the sidecar had already claimed the run was fine.
        probe.sim_transport = o.sim_transport;
        o.metrics.source = determinism_lab::make_capture_source(probe)->source_code();
    } catch (const std::exception& e) {
        std::cerr << "capture: " << e.what() << std::endl;
        return EXIT_FAILURE;
    }
    const determinism_lab::GpuIdentity gpu_identity = determinism_lab::probe_gpu_identity();
    o.metrics.gpu_target = gpu_identity.target;
    const int64_t expected_gpu = o.metrics.expected_gpu_target == "igpu"
        ? determinism_lab::kGpuIntegrated
        : o.metrics.expected_gpu_target == "dgpu" ? determinism_lab::kGpuDiscrete
                                                     : determinism_lab::kGpuUnknown;
    if (o.metrics.gpu_target == determinism_lab::kGpuUnknown
        || (expected_gpu != determinism_lab::kGpuUnknown && o.metrics.gpu_target != expected_gpu)) {
        std::cerr << "GPU probe did not match --gpu-target=" << o.metrics.expected_gpu_target
                  << "; refusing to label the run with a guessed device class" << std::endl;
        return EXIT_FAILURE;
    }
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
    // Assemble the runtime knob configuration for Stage E. dev_id 0 because CUDA_VISIBLE_DEVICES
    // already selects the target GPU. A requested K1/K3 must validate before a sidecar is written.
    determinism_lab::KnobConfig knobs;
    knobs.k1_rt = o.knob_k1;
    knobs.k2_threads = o.knob_k2;
    knobs.k3_greenctx = o.knob_k3;
    knobs.critical_core = o.critical_core;
    knobs.load_core = o.load_core;
    knobs.dispatcher_core = o.dispatcher_core;
    knobs.use_critical_core = true;
    knobs.use_load_core = o.enable_load;
    knobs.use_dispatcher_core = true;
    knobs.critical_sms = o.critical_sms;
    knobs.load_sms = o.load_sms;
    knobs.dev_id = 0;
    knobs.scheduler_workers = o.scheduler_workers;
    knobs.greedy_check_recession_ms = o.greedy_check_recession_ms;
    knobs.scheduler = o.scheduler_mode == "greedy"
        ? determinism_lab::RuntimeScheduler::kGreedy
        : determinism_lab::RuntimeScheduler::kEventBased;
    knobs.ebs_queue_stealing = o.scheduler_mode == "simple" ? false : o.ebs_queue_stealing;
    knobs.ebs_worker_postcheck_fastpath
        = o.scheduler_mode == "simple" ? false : o.ebs_worker_postcheck_fastpath;
    knobs.ebs_log_perf_stats = o.ebs_log_perf_stats;
    if (o.runtime_controls_explicit) {
        knobs.dispatcher_policy = determinism_lab::parse_thread_policy(o.dispatcher_policy);
        knobs.dispatcher_priority = static_cast<uint32_t>(o.dispatcher_priority);
        knobs.configured_dispatcher_core = o.dispatcher_cpu;
        knobs.critical_role.dedicated_pool = o.critical_pool == "dedicated";
        knobs.critical_role.policy = determinism_lab::parse_thread_policy(o.critical_policy);
        knobs.critical_role.priority = static_cast<uint32_t>(o.critical_priority);
        knobs.critical_role.cpus = determinism_lab::parse_cpu_set(o.critical_cpus);
        knobs.critical_role.deadline = { o.critical_runtime_us, o.critical_deadline_us,
            o.critical_period_us };
        knobs.load_role.dedicated_pool = o.ai_pool == "dedicated";
        knobs.load_role.policy = determinism_lab::parse_thread_policy(o.ai_policy);
        knobs.load_role.priority = static_cast<uint32_t>(o.ai_priority);
        knobs.load_role.cpus = determinism_lab::parse_cpu_set(o.ai_cpus);
        knobs.load_role.deadline = { o.ai_runtime_us, o.ai_deadline_us, o.ai_period_us };
        knobs.pm_qos_latency_us = o.pm_qos_latency_us;
        knobs.critical_flow = o.critical_flow;
        knobs.critical_flow_capacity = o.critical_flow_capacity;
        knobs.load_flow = o.ai_flow;
        knobs.load_flow_capacity = o.ai_flow_capacity;
    } else {
        // Released compatibility: K1 was critical FIFO80 + dispatcher FIFO80@CPU5 + PM-QoS 0;
        // K2 added dedicated normal pools pinned to CPU7/CPU9. Preserve those exact bytes.
        if (o.knob_k1) {
            knobs.dispatcher_policy = determinism_lab::ThreadSchedulingPolicy::kFifo;
            knobs.dispatcher_priority = 80;
            knobs.configured_dispatcher_core = o.dispatcher_core;
            knobs.critical_role.dedicated_pool = true;
            knobs.critical_role.policy = determinism_lab::ThreadSchedulingPolicy::kFifo;
            knobs.critical_role.priority = 80;
            knobs.pm_qos_latency_us = 0;
        }
        if (o.knob_k2) {
            knobs.critical_role.dedicated_pool = true;
            knobs.critical_role.cpus = { static_cast<uint32_t>(o.critical_core) };
            knobs.load_role.dedicated_pool = true;
            knobs.load_role.cpus = { static_cast<uint32_t>(o.load_core) };
        }
    }
    {
        struct utsname un {};
        knobs.have_rt_kernel = (uname(&un) == 0)
            && (std::string(un.version).find("PREEMPT_RT") != std::string::npos);
    }
    try {
        determinism_lab::validate_knob_config(knobs);
    } catch (const std::exception& e) {
        std::cerr << "knobs: " << e.what() << std::endl;
        return EXIT_FAILURE;
    }
    if (o.validate_only) {
        std::cout << "critical_path: configuration preflight passed" << std::endl;
        return EXIT_SUCCESS;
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
        capture_cfg.sim_transport = o.sim_transport;
        capture_cfg.sim_width = o.sim_width;
        capture_cfg.sim_height = o.sim_height;
        capture_cfg.sim_bytes = o.sim_bytes;
        capture_cfg.sim_fps = o.sim_fps;
        capture_cfg.sim_port = o.sim_port;
        capture_cfg.sim_chunk = o.sim_chunk;

        // Does this run need the sensor bridge brought up? Asked once, here. The webcam path needs
        // no CUDA DRIVER context (the Holoscan ops use the runtime API), no PTP and no FPGA -- and
        // that difference is about BRING-UP, not about the measurement graph, which is why it now
        // lives in main() instead of in a second application.
        const bool needs_bridge = (o.transport != "v4l2") && (o.transport != "sim");
        bool ptp_locked = false;
        bool ptp_warm_start = false;
        int64_t ptp_offset_ns = 0;
        if (o.transport == "sim") {
            // Print the ACHIEVED geometry, not the requested one: --sim-bytes rounds up to a whole
            // row, so the two differ, and the number that reaches the wire is the one that belongs
            // in the log next to the numbers it produced.
            int sw = o.sim_width, sh = o.sim_height;
            determinism_lab::resolve_sim_geometry(o.sim_bytes, sw, sh);
            std::cout << "critical_path: source=sim transport=" << o.sim_transport << " " << sw
                      << "x" << sh << " RGBA (" << (static_cast<int64_t>(sw) * sh * 4)
                      << " B/frame) @" << o.sim_fps << "fps frame-limit=" << o.frame_limit
                      << std::endl;
        } else if (!needs_bridge) {
            std::cout << "critical_path: source=v4l2 device=" << o.video_device << " "
                      << o.video_width << "x" << o.video_height << " " << o.video_format << " @"
                      << o.video_fps << "fps frame-limit=" << o.frame_limit << std::endl;
        }

#ifndef HAVE_HOLOLINK
        if (needs_bridge) {
            std::cerr << "This build has no hololink support (built with HAVE_HOLOLINK=OFF); "
                         "use --source v4l2, or --source sim if nothing is attached."
                      << std::endl;
            return EXIT_FAILURE;
        }
#else
        // Outlives the application, which holds raw pointers into it through CaptureConfig. Null
        // on the webcam path, where there is no bridge to bring up.
        std::unique_ptr<determinism_lab::BridgeSession> bridge;
        InstrumentThreads instruments;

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
            bridge_opts.exposure = o.exposure;
            bridge_opts.analog_gain = o.analog_gain;
            bridge_opts.digital_gain = o.digital_gain;
            bridge = determinism_lab::bring_up_bridge(bridge_opts);
            ptp_locked = bridge->ptp_locked();
            ptp_warm_start = bridge->warm_start();
            ptp_offset_ns = bridge->ptp_offset_ns();

            capture_cfg.cuda_context = bridge->cuda_context();
            capture_cfg.cuda_device_ordinal = bridge->cuda_device_ordinal();
            capture_cfg.channel = bridge->channel();
            capture_cfg.camera = bridge->camera();
        }
#endif // HAVE_HOLOLINK

        // Build the effective manifest from the same fully populated CaptureConfig compose() will
        // use. HSB geometry is only authoritative after bridge bring-up configured the camera.
        auto manifest_source = determinism_lab::make_capture_source(capture_cfg);
        const int64_t effective_source_code = manifest_source->source_code();
        if (effective_source_code != o.metrics.source) {
            throw std::runtime_error("capture selection changed during startup; refusing to write "
                                     "an ambiguous run sidecar");
        }
        const int effective_width = manifest_source->frame_width();
        const int effective_height = manifest_source->frame_height();
        if (effective_width <= 0 || effective_height <= 0) {
            throw std::runtime_error("capture source did not report valid effective geometry");
        }

        const std::string effective_source
            = determinism_lab::source_family_name(effective_source_code);
        const std::string effective_transport
            = determinism_lab::source_transport_name(effective_source_code);
        if (effective_source == "unknown" || effective_transport == "unknown") {
            throw std::runtime_error("capture source returned an unknown source code");
        }
        const double effective_fps = effective_source == "sim" ? o.sim_fps
            : effective_source == "v4l2"                       ? o.video_fps
                                                                  : 60.0;

        determinism_lab::RunDescription run;
        run.application_id = "critical-path";
        run.host_id = o.metrics.host_id;
        run.device_uuid = o.metrics.device_uuid;
        run.source = effective_source_code;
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
        run.topology = "single";
        run.requested_source = o.source;
        run.effective_source = effective_source;
        run.transport = effective_transport;
        run.sim_transport = effective_source == "sim" ? o.sim_transport : "";
        run.video_format = effective_source == "v4l2" ? o.video_format : "";
        run.v4l2_endpoint_fingerprint_sha256 = effective_source == "v4l2"
            ? o.v4l2_endpoint_fingerprint_sha256 : "";
        run.width = effective_width;
        run.height = effective_height;
        run.fps = effective_fps;
        run.deadline_ms = 1000.0 / effective_fps;
        run.sim_chunk = effective_source == "sim"
            ? determinism_lab::effective_sim_chunk_bytes(o.sim_transport,
                  static_cast<int64_t>(effective_width) * effective_height * 4, o.sim_chunk)
            : 0;
        run.pattern_enabled = effective_source == "hsb" && o.pattern_set;
        run.pattern = o.pattern;
        run.exposure = effective_source == "hsb" ? o.exposure : -1;
        run.analog_gain = effective_source == "hsb" ? o.analog_gain : -1;
        run.digital_gain = effective_source == "hsb" ? o.digital_gain : -1;
        run.ptp_locked = ptp_locked;
        run.ptp_warm_start = ptp_warm_start;
        run.ptp_offset_ns = ptp_offset_ns;
        run.dynamic_input_dims = o.workload.dynamic_input_dims;
        run.result_sync = o.metrics.result_sync;
        run.scheduler = o.scheduler_mode;
        run.workers = o.scheduler_workers;
        if (o.runtime_controls_explicit) {
            run.scheduling_requested_json = determinism_lab::scheduling_json(knobs);
            run.scheduling_effective_json = run.scheduling_requested_json;
            run.runtime_attestation_status = "pending";
        }
        run.knobs_requested = (o.knob_k1 ? "k1" : "")
            + std::string(o.knob_k1 && (o.knob_k2 || o.knob_k3) ? "," : "")
            + (o.knob_k2 ? "k2" : "")
            + std::string(o.knob_k2 && o.knob_k3 ? "," : "") + (o.knob_k3 ? "k3" : "");
        run.knobs_effective = o.metrics.knobs;
        run.critical_sms = o.knob_k3 ? knobs.critical_sms : 0;
        run.load_sms = o.knob_k3 ? knobs.load_sms : 0;
        run.cuda_mps_requested = o.cuda_mps_requested;
        run.cuda_mps_active = o.cuda_mps_active;
        run.engine_path = o.enable_load ? o.engine_path : "";
        run.engine_sha256 = o.enable_load ? o.engine_sha256 : "";
        run.ai_model = o.enable_load ? o.ai_model : "";
        run.git_revision = o.git_revision;
        run.git_dirty = o.git_dirty;
        run.deployment_manifest_sha256 = o.deployment_manifest_sha256;
        run.binary_sha256 = o.binary_sha256;
        run.image_id = o.image_id;
        run.gpu_uuid = gpu_identity.uuid;
        run.gpu_name = gpu_identity.name;
        run.cuda_driver_version = gpu_identity.driver_version;
        {
            struct utsname manifest_un {};
            run.kernel_release
                = uname(&manifest_un) == 0 ? manifest_un.release : std::string("unknown");
        }
        const auto prepared_sidecar
            = determinism_lab::prepare_run_sidecar(o.metrics.metrics_dir, run);
        o.metrics.metrics_file = prepared_sidecar.metrics_file;

        // ---- 4. APP CONSTRUCTION -------------------------------------------------------------
        auto application = holoscan::make_application<CriticalUnderLoadApp>(capture_cfg,
            o.frame_limit, o.enable_load, o.engine_path, o.metrics, o.show_camera, o.show_depth,
            knobs, o.workload);
        // t0/t1 flow to InstrumentationOp through the app metadata dictionary.
        application->enable_metadata(true);
        determinism_lab::configure_scheduler(*application, knobs);
        // K1 (must precede run(), which activates the graph + reads the dispatcher env). K1 has
        // already been rejected if this is not a PREEMPT_RT host.
        determinism_lab::apply_dispatcher_env(knobs);
        determinism_lab::apply_pm_qos(knobs);
        determinism_lab::apply_branch_flow_environment(knobs);
        // Compose builds the requested K1/K2 thread-pool resources. Publish provenance only after
        // that succeeds; run() sees the graph is already composed and proceeds to activation.
        application->compose_graph();
        determinism_lab::publish_run_sidecar(prepared_sidecar);

#ifdef HAVE_HOLOLINK
        // Optional instruments start only after cold or warm PTP qualification. Their files are
        // opened synchronously, so a requested instrument that cannot record aborts before run().
        if (bridge) {
            if (o.ptp_monitor) {
                const std::string ptp_csv = o.metrics.metrics_dir + "/ptp_host"
                    + std::to_string(o.metrics.host_id) + ".csv";
                std::cout << "ptp-monitor: sampling FPGA offset-from-master 1 Hz -> " << ptp_csv
                          << std::endl;
                instruments.add(start_ptp_monitor(
                    bridge->hololink(), ptp_csv, instruments.stop_signal()));
            }
            if (o.latency_probe) {
                const std::string probe_csv = o.metrics.metrics_dir + "/probe_host"
                    + std::to_string(o.metrics.host_id) + ".csv";
                std::cout << "latency-probe: stepping digital gain every 20 s -> " << probe_csv
                          << std::endl;
                instruments.add(start_latency_probe(
                    bridge->camera_shared(), probe_csv, instruments.stop_signal()));
            }
        }
#endif // HAVE_HOLOLINK

        std::cout << "Calling run" << std::endl;
        application->run();

#ifdef HAVE_HOLOLINK
        // Stop the instrument threads before the session goes away underneath them. The bridge
        // itself (Hololink session + CUDA primary context) is released by ~BridgeSession.
        instruments.stop_and_join();
        if (bridge) {
            bridge->stop();
        }
#endif // HAVE_HOLOLINK
    } catch (const std::exception& e) {
        std::cerr << e.what() << std::endl;
        return EXIT_FAILURE;
    }

    return 0;
}
