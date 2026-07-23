/*
 * critical_under_load: Determinism Lab Act 1 -- critical branch only.
 *
 * Pipeline: RoceReceiverOp -> CsiToBayerOp -> RoiReduceOp -> InstrumentationOp
 *
 * Headless by nature. Camera setup mirrors hololink examples/imx274_player.cpp.
 */

#include <getopt.h>

#include <chrono>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <ctime>
#include <iostream>
#include <memory>
#include <string>
#include <thread>

#include <hololink/common/cuda_helper.hpp>
#include <hololink/core/data_channel.hpp>
#include <hololink/core/enumerator.hpp>
#include <hololink/core/hololink.hpp>
#include <hololink/core/logging.hpp>
#include <hololink/operators/csi_to_bayer/csi_to_bayer.hpp>
#include <hololink/operators/image_processor/image_processor.hpp>
#include <hololink/operators/roce_receiver/roce_receiver_op.hpp>
#include <hololink/sensors/camera/imx274/native_imx274_sensor.hpp>

#include <holoscan/holoscan.hpp>
#include <holoscan/operators/bayer_demosaic/bayer_demosaic.hpp>
#include <holoscan/operators/format_converter/format_converter.hpp>
#include <holoscan/operators/holoviz/holoviz.hpp>
#include <holoscan/operators/inference/inference.hpp>

#include "common/metrics_wire.hpp"
#include "operators/depth_colorize/depth_colorize.hpp"
#include "operators/gpu_load/null_sink.hpp"
#include "operators/instrumentation/instrumentation.hpp"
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
};

class CriticalUnderLoadApp : public holoscan::Application {
public:
    explicit CriticalUnderLoadApp(CUcontext cuda_context, int cuda_device_ordinal,
        hololink::DataChannel& hololink_channel, const std::string& ibv_name, uint32_t ibv_port,
        std::shared_ptr<hololink::sensors::NativeImx274Sensor> camera,
        hololink::sensors::imx274_mode::Mode camera_mode, int64_t frame_limit, bool enable_load,
        const std::string& engine_path, const MetricsConfig& metrics, bool show_camera,
        bool show_depth)
        : cuda_context_(cuda_context)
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

        auto csi_to_bayer_pool = make_resource<BlockMemoryPool>("csi_to_bayer_pool",
            1, // storage_type: device memory
            camera_->get_width() * sizeof(uint16_t) * camera_->get_height(), // block_size
            4 // num_blocks
        );
        auto csi_to_bayer_operator = make_operator<hololink::operators::CsiToBayerOp>(
            "csi_to_bayer", Arg("allocator", csi_to_bayer_pool),
            Arg("cuda_device_ordinal", cuda_device_ordinal_));
        camera_->configure_converter(csi_to_bayer_operator);

        const size_t frame_size = csi_to_bayer_operator->get_csi_length();
        auto receiver_operator = make_operator<hololink::operators::RoceReceiverOp>("receiver",
            condition, Arg("frame_size", frame_size), Arg("frame_context", cuda_context_),
            Arg("ibv_name", ibv_name_), Arg("ibv_port", ibv_port_),
            Arg("hololink_channel", &hololink_channel_),
            Arg("device_start", std::function<void()>([this] { camera_->start(); })),
            Arg("device_stop", std::function<void()>([this] { camera_->stop(); })));

        auto roi_reduce_operator = make_operator<determinism_lab::RoiReduceOp>("roi_reduce",
            Arg("roi_width", 128), Arg("roi_height", 128));

        const int64_t record_capacity = frame_limit_ ? frame_limit_ : 4096;
        auto instrumentation_operator = make_operator<determinism_lab::InstrumentationOp>(
            "instrumentation", Arg("record_capacity", record_capacity),
            Arg("print_every", int64_t { 60 }), Arg("metrics_file", metrics_.metrics_file));

        add_flow(receiver_operator, csi_to_bayer_operator, { { "output", "input" } });
        add_flow(csi_to_bayer_operator, roi_reduce_operator, { { "output", "input" } });
        add_flow(roi_reduce_operator, instrumentation_operator, { { "output", "input" } });

        const auto bayer_format_viz = camera_->get_bayer_format();
        const auto pixel_format_viz = camera_->get_pixel_format();

        // Optional camera-view Holoviz (--show-camera): a THIRD consumer of the same
        // Bayer frame off csi_to_bayer (critical + load + camera-viz). Mirrors the Stage A
        // imx274_player viz chain: ImageProcessorOp -> BayerDemosaicOp (RGBA16) -> HolovizOp
        // presenting on the monitor. Purpose: put GPU graphics-rendering load next to the
        // critical path so we can measure whether rendering perturbs it. Metadata is OFF on
        // every op here so this extra fan-out never races the critical branch's metadata
        // merge (see the load-branch note below).
        if (show_camera_) {
            auto image_processor_camera = make_operator<hololink::operators::ImageProcessorOp>(
                "image_processor_camera", Arg("optical_black", 50),
                Arg("bayer_format", int(bayer_format_viz)),
                Arg("pixel_format", int(pixel_format_viz)));

            const uint32_t rgba_components_per_pixel = 4;
            auto demosaic_camera_pool = make_resource<BlockMemoryPool>("demosaic_pool_camera",
                1, // device memory
                camera_->get_width() * rgba_components_per_pixel * sizeof(uint16_t)
                    * camera_->get_height(),
                4);
            auto demosaic_camera = make_operator<ops::BayerDemosaicOp>("demosaic_camera",
                Arg("pool", demosaic_camera_pool), Arg("generate_alpha", true),
                Arg("alpha_value", 65535), Arg("bayer_grid_pos", int(bayer_format_viz)),
                Arg("interpolation_mode", 0));

            auto holoviz_camera = make_operator<ops::HolovizOp>("holoviz_camera",
                Arg("headless", false), Arg("framebuffer_srgb", true),
                Arg("window_title", std::string("Determinism Lab -- Camera")));

            for (auto& op : {
                     std::static_pointer_cast<holoscan::Operator>(image_processor_camera),
                     std::static_pointer_cast<holoscan::Operator>(demosaic_camera),
                     std::static_pointer_cast<holoscan::Operator>(holoviz_camera),
                 }) {
                op->enable_metadata(false);
            }

            add_flow(csi_to_bayer_operator, image_processor_camera, { { "output", "input" } });
            add_flow(image_processor_camera, demosaic_camera, { { "output", "receiver" } });
            add_flow(demosaic_camera, holoviz_camera, { { "transmitter", "receivers" } });
        }

        if (!enable_load_) {
            return;
        }

        // GPU-load branch (Depth Anything ViT-S): fan out the same Bayer frame off
        // csi_to_bayer, run the heavy transformer to create GPU contention, discard the
        // result. Exists only to pressure the shared GPU against the critical branch.
        const auto bayer_format = camera_->get_bayer_format();
        const auto pixel_format = camera_->get_pixel_format();
        auto image_processor_load = make_operator<hololink::operators::ImageProcessorOp>(
            "image_processor_load", Arg("optical_black", 50),
            Arg("bayer_format", int(bayer_format)), Arg("pixel_format", int(pixel_format)));

        const uint32_t rgba_components_per_pixel = 4;
        auto demosaic_pool = make_resource<BlockMemoryPool>("demosaic_pool_load",
            1, // device memory
            camera_->get_width() * rgba_components_per_pixel * sizeof(uint16_t)
                * camera_->get_height(),
            3);
        auto demosaic_load = make_operator<ops::BayerDemosaicOp>("demosaic_load",
            Arg("pool", demosaic_pool), Arg("generate_alpha", true), Arg("alpha_value", 65535),
            Arg("bayer_grid_pos", int(bayer_format)), Arg("interpolation_mode", 0));

        // Preprocess to the engine input (RGB 518x518 float32 [0,1], matching the holohub
        // depth_anything_v2 app; NO ImageNet mean/std). FormatConverter only reaches float32
        // from 8-bit RGBA, so from the demosaic's RGBA-16 we chain: RGBA16 -> RGB888 (+resize)
        // -> RGBA8888 -> float32. Extra GPU work here is harmless (even helpful) for an
        // antagonist branch whose output is discarded; the critical branch is what we measure.
        // Resize is only supported on 8-bit data, so it happens in the final rgba8888->float32
        // stage (as in holohub), not on the 16-bit input.
        auto fc1 = make_operator<ops::FormatConverterOp>("fc1_load",
            Arg("in_dtype", std::string("rgba16161616")), Arg("out_dtype", std::string("rgb888")),
            Arg("pool", make_resource<UnboundedAllocator>("fc1_pool_load")));
        auto fc2 = make_operator<ops::FormatConverterOp>("fc2_load",
            Arg("in_dtype", std::string("rgb888")), Arg("out_dtype", std::string("rgba8888")),
            Arg("pool", make_resource<UnboundedAllocator>("fc2_pool_load")));
        auto format_converter_load = make_operator<ops::FormatConverterOp>("fc3_load",
            Arg("in_dtype", std::string("rgba8888")),
            Arg("out_tensor_name", std::string("preprocessed")),
            Arg("out_dtype", std::string("float32")), Arg("resize_width", 518),
            Arg("resize_height", 518), Arg("scale_min", 0.0F), Arg("scale_max", 1.0F),
            Arg("out_channel_order", std::vector<int>{ 0, 1, 2 }),
            Arg("pool", make_resource<UnboundedAllocator>("fc3_pool_load")));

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
            Arg("allocator", make_resource<UnboundedAllocator>("inference_pool_load")));

        // The load branch is a discard-output antagonist that needs no frame metadata.
        // With app metadata enabled + fan-out + the multithreaded scheduler, having a
        // SECOND branch merge csi_to_bayer's metadata concurrently races in
        // MetadataDictionary::update and intermittently segfaults. Disabling metadata on
        // the load-branch ops removes that second consumer while the critical branch keeps
        // metadata (needed for PTP timestamps after the HSB FPGA reflash).
        for (auto& op : { std::static_pointer_cast<holoscan::Operator>(image_processor_load),
                 std::static_pointer_cast<holoscan::Operator>(demosaic_load),
                 std::static_pointer_cast<holoscan::Operator>(fc1),
                 std::static_pointer_cast<holoscan::Operator>(fc2),
                 std::static_pointer_cast<holoscan::Operator>(format_converter_load),
                 std::static_pointer_cast<holoscan::Operator>(da_inference) }) {
            op->enable_metadata(false);
        }

        add_flow(csi_to_bayer_operator, image_processor_load, { { "output", "input" } });
        add_flow(image_processor_load, demosaic_load, { { "output", "receiver" } });
        add_flow(demosaic_load, fc1, { { "transmitter", "source_video" } });
        add_flow(fc1, fc2, { { "tensor", "source_video" } });
        add_flow(fc2, format_converter_load, { { "tensor", "source_video" } });
        add_flow(format_converter_load, da_inference, { { "tensor", "receivers" } });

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
        } else {
            // No depth viz: discard the inference output (pure antagonist).
            auto null_sink = make_operator<determinism_lab::NullSinkOp>("null_sink");
            null_sink->enable_metadata(false);
            add_flow(da_inference, null_sink, { { "transmitter", "input" } });
        }
    }

private:
    const CUcontext cuda_context_;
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
};

// ptp_synchronize() only waits for FPGA_PTP_SYNC_STAT (sync messages seen);
// after hololink->reset() the FPGA PTP servo still needs tens of seconds to
// pull its clock onto the master. Poll the offset-from-master register until
// it stays small, so t0 and the host clock really share a time domain.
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

void usage(const char* program)
{
    std::cout
        << "Usage: " << program << " [options]" << std::endl
        << "Options:" << std::endl
        << "  -h, --help                  display this information" << std::endl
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
    std::string engine_path = "/work/models/depth_anything_v2_vits_dgpu.engine";
    MetricsConfig metrics;
    holoscan::LogLevel log_level = holoscan::LogLevel::INFO;

    const struct option long_options[] = {
        { "help", no_argument, nullptr, 'h' },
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
            if (name == "hololink") {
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
    if ((camera_mode_index < 0)
        || (camera_mode_index >= hololink::sensors::imx274_mode::IMX274_MODE_COUNT)) {
        std::cerr << "Invalid --camera-mode " << camera_mode_index << std::endl;
        return EXIT_FAILURE;
    }
    const auto camera_mode
        = static_cast<hololink::sensors::imx274_mode::Mode>(camera_mode_index);
    // The depth-map viz shows the Depth Anything output, which only exists on the load
    // branch; without --load there is nothing to display, so ignore --show-depth.
    if (show_depth && !enable_load) {
        std::cerr << "--show-depth requires --load (depth comes from the load branch); "
                     "ignoring --show-depth."
                  << std::endl;
        show_depth = false;
    }
    // Reflect load state into the knobs bitmask so the dashboard annotates it (b0=load).
    metrics.source = 3; // roce (T7000); refine per --transport in Stage F
    if (enable_load) {
        metrics.knobs |= determinism_lab::kKnobLoad;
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
                "\"show_depth\":%s,\"camera_mode\":%d,\"frame_limit\":%lld}\n",
                run_id.c_str(), static_cast<long long>(now_t),
                static_cast<long long>(metrics.host_id), static_cast<long long>(metrics.source),
                static_cast<long long>(metrics.gpu_target), static_cast<long long>(metrics.knobs),
                enable_load ? "true" : "false", show_camera ? "true" : "false",
                show_depth ? "true" : "false", camera_mode_index,
                static_cast<long long>(frame_limit));
            std::fclose(j);
        }
        std::cout << "metrics run: " << metrics.metrics_file << std::endl;
    }

    try {
        holoscan::set_log_level(log_level);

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
            frame_limit, enable_load, engine_path, metrics, show_camera, show_depth);
        // t0/t1 flow to InstrumentationOp through the app metadata dictionary.
        application->enable_metadata(true);
        application->scheduler(application->make_scheduler<holoscan::EventBasedScheduler>(
            "event-based", holoscan::Arg("worker_thread_number", static_cast<int64_t>(3))));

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
                throw std::runtime_error(
                    "Failed to synchronize PTP; is ptp4l running on the host?");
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

        std::cout << "Calling run" << std::endl;
        application->run();
        hololink->stop();

        CudaCheck(cuDevicePrimaryCtxRelease(cu_device));
    } catch (std::exception& e) {
        std::cout << e.what() << std::endl;
        return -1;
    }

    return 0;
}
