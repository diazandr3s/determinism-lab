/*
 * Depth Anything as a GPU antagonist: a monocular depth transformer run at frame rate purely to
 * contend for the GPU. Its output is discarded unless the depth viewer wants it.
 *
 * The preprocessing chain is the whole reason this needed an interface. How many stages there are
 * depends on what the CAPTURE SOURCE hands over, and both apps used to spell it out inline:
 *
 *   corrected Bayer   demosaic -> RGBA16 -> RGB888 -> RGBA8888 -> float32
 *   RGBA8888 (webcam) float32
 *
 * FormatConverterOp can only reach float32 from 8-bit RGBA, which is why the Bayer path walks
 * down through 8-bit rather than converting directly. Extra GPU work is harmless -- even helpful
 * -- for a branch whose output is thrown away; the critical branch is what we measure.
 */
#include "workload/gpu_workload.hpp"

#include <holoscan/operators/bayer_demosaic/bayer_demosaic.hpp>
#include <holoscan/operators/format_converter/format_converter.hpp>
#include <holoscan/operators/inference/inference.hpp>

namespace determinism_lab {

namespace {

    class DepthAnythingWorkload : public GpuWorkload {
    public:
        explicit DepthAnythingWorkload(const GpuWorkloadConfig& cfg)
            : cfg_(cfg)
        {
        }

        WorkloadGraph compose(holoscan::Application& app) override
        {
            using namespace holoscan;
            const bool frames_are_bayer = cfg_.bayer_format >= 0;

            // Final stage, shared by both front-ends: reaches float32 and names the tensor the
            // engine binds to. Resize only works on 8-bit data, so it happens here (as in
            // holohub) rather than on 16-bit input.
            //
            // Its input tensor name depends on whether it is the ENTRY of the chain or the tail
            // of one: entering from the tee it must ask for the tee's tensor, but behind fc2 it
            // reads that operator's unnamed output.
            auto to_float = app.make_operator<ops::FormatConverterOp>("fc3_load",
                Arg("in_dtype", std::string("rgba8888")),
                Arg("in_tensor_name", frames_are_bayer ? std::string("") : cfg_.tee_tensor),
                Arg("out_tensor_name", std::string("preprocessed")),
                Arg("out_dtype", std::string("float32")),
                Arg("resize_width", cfg_.input_size), Arg("resize_height", cfg_.input_size),
                Arg("scale_min", 0.0F), Arg("scale_max", 1.0F),
                Arg("out_channel_order", std::vector<int> { 0, 1, 2 }),
                Arg("pool", app.make_resource<UnboundedAllocator>("fc3_pool_load")), cfg_.stream);

            std::vector<std::shared_ptr<Operator>> built;
            std::shared_ptr<Operator> entry;
            std::string entry_port;

            if (frames_are_bayer) {
                const uint32_t rgba_components_per_pixel = 4;
                auto demosaic_pool = app.make_resource<BlockMemoryPool>("demosaic_pool_load",
                    1, // device memory
                    static_cast<uint64_t>(cfg_.frame_width) * rgba_components_per_pixel
                        * sizeof(uint16_t) * cfg_.frame_height,
                    cfg_.pool_blocks);
                auto demosaic = app.make_operator<ops::BayerDemosaicOp>("demosaic_load",
                    Arg("pool", demosaic_pool), Arg("in_tensor_name", cfg_.tee_tensor),
                    Arg("generate_alpha", true), Arg("alpha_value", 65535),
                    Arg("bayer_grid_pos", cfg_.bayer_format), Arg("interpolation_mode", 0),
                    cfg_.stream);
                auto fc1 = app.make_operator<ops::FormatConverterOp>("fc1_load",
                    Arg("in_dtype", std::string("rgba16161616")),
                    Arg("out_dtype", std::string("rgb888")),
                    Arg("pool", app.make_resource<UnboundedAllocator>("fc1_pool_load")),
                    cfg_.stream);
                auto fc2 = app.make_operator<ops::FormatConverterOp>("fc2_load",
                    Arg("in_dtype", std::string("rgb888")),
                    Arg("out_dtype", std::string("rgba8888")),
                    Arg("pool", app.make_resource<UnboundedAllocator>("fc2_pool_load")),
                    cfg_.stream);

                app.add_flow(demosaic, fc1, { { "transmitter", "source_video" } });
                app.add_flow(fc1, fc2, { { "tensor", "source_video" } });
                app.add_flow(fc2, to_float, { { "tensor", "source_video" } });

                built = { demosaic, fc1, fc2, to_float };
                entry = demosaic;
                entry_port = "receiver";
            } else {
                built = { to_float };
                entry = to_float;
                entry_port = "source_video";
            }

            // The engine. model "depth" -> the "preprocessed" input tensor; output named
            // "inference_output" (the engine's own binding names are handled inside InferenceOp).
            ops::InferenceOp::DataMap model_path_map;
            model_path_map.insert("depth", cfg_.engine_path);
            ops::InferenceOp::DataVecMap pre_processor_map;
            pre_processor_map.insert("depth", { "preprocessed" });
            ops::InferenceOp::DataVecMap inference_map;
            inference_map.insert("depth", { "inference_output" });
            auto inference = app.make_operator<ops::InferenceOp>("da_inference",
                Arg("backend", std::string("trt")), Arg("model_path_map", model_path_map),
                Arg("pre_processor_map", pre_processor_map), Arg("inference_map", inference_map),
                Arg("is_engine_path", true), Arg("input_on_cuda", true),
                Arg("output_on_cuda", true), Arg("enable_fp16", true),
                // DA3 exports a dynamic height/width. Without this holoinfer treats the binding
                // as fixed-rank and rejects Holoscan's rank-3 HWC tensor with "Input tensor
                // preprocessed has rank: 3, Model expects the rank to be 4" -- which is why the
                // static DA2 engines worked and the dynamic DA3 one did not.
                Arg("dynamic_input_dims", cfg_.dynamic_input_dims),
                // CUDA Graphs (on by default) are incompatible with this dynamic-shape path: TRT
                // reports "CUDA Graphs enabled but allocated blocking CUDA stream; falling back
                // to internally-created non-blocking stream", then enqueueV3 dies inside the
                // capture with cudaErrorStreamCaptureInvalidated. Graph capture buys little here
                // anyway -- one big ViT enqueue per frame, not a long tail of small launches.
                Arg("enable_cuda_graphs", false),
                Arg("allocator", app.make_resource<UnboundedAllocator>("inference_pool_load")),
                cfg_.stream);
            app.add_flow(to_float, inference, { { "tensor", "receivers" } });
            built.push_back(inference);

            return WorkloadGraph { entry, entry_port, inference, "transmitter", std::move(built) };
        }

        std::string description() const override
        {
            return "Depth Anything (TensorRT, " + std::to_string(cfg_.input_size) + "x"
                + std::to_string(cfg_.input_size) + ", "
                + (cfg_.dynamic_input_dims ? "dynamic" : "static") + ")";
        }

    private:
        const GpuWorkloadConfig cfg_;
    };

} // namespace

std::string available_workloads() { return "depth_anything"; }

std::unique_ptr<GpuWorkload> make_gpu_workload(const GpuWorkloadConfig& cfg)
{
    if (cfg.kind.empty() || cfg.kind == "depth_anything") {
        return std::make_unique<DepthAnythingWorkload>(cfg);
    }
    throw std::runtime_error("unknown GPU workload '" + cfg.kind + "'; available: "
        + available_workloads());
}

} // namespace determinism_lab
