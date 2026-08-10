#include "capture/synthetic_source.hpp"

#include <stdexcept>

#include <holoscan/operators/format_converter/format_converter.hpp>

#include "common/metrics_wire.hpp"
#include "common/synthetic_contract.hpp"
#include "operators/arrival_stamp/arrival_stamp.hpp"
#include "operators/synthetic_capture/synthetic_capture.hpp"

namespace determinism_lab {

void resolve_sim_geometry(int64_t sim_bytes, int& width, int& height)
{
    const SyntheticGeometry geometry = resolve_synthetic_geometry(width, height, sim_bytes);
    width = geometry.width;
    height = geometry.height;
}

SyntheticSource::SyntheticSource(const CaptureConfig& cfg)
    : cfg_(cfg)
    , width_(cfg.sim_width)
    , height_(cfg.sim_height)
{
    SimTransport unused {};
    if (!parse_sim_transport(cfg_.sim_transport, unused)) {
        // Fail HERE rather than at graph activation. The factory constructs a source purely to ask
        // it what it is (main.cpp does exactly that before writing the run sidecar), so a bad
        // transport name should be rejected at the first opportunity, naming what was expected --
        // not thirty seconds later from inside an operator's start().
        throw std::runtime_error("sim transport '" + cfg_.sim_transport
            + "' is not one of: memory, pcie, udp, tcp");
    }
    resolve_sim_geometry(cfg_.sim_bytes, width_, height_);
    if (width_ <= 0 || height_ <= 0) {
        throw std::runtime_error("sim geometry must be positive (got "
            + std::to_string(width_) + "x" + std::to_string(height_) + ")");
    }
}

CaptureGraph SyntheticSource::compose(holoscan::Application& app)
{
    using namespace holoscan;

    // One block per possible in-flight entity. Ownership is returned by the tensor deleter, not
    // by a producer-side modulo index, so backlog cannot overwrite a frame still in use.
    auto generator_pool = app.make_resource<BlockMemoryPool>("synthetic_output_pool",
        1, // device memory
        static_cast<uint64_t>(width_) * height_ * 4,
        cfg_.pool_blocks);
    auto generator = app.make_operator<SyntheticCaptureOp>("synthetic", cfg_.condition,
        Arg("transport", cfg_.sim_transport), Arg("width", static_cast<int32_t>(width_)),
        Arg("height", static_cast<int32_t>(height_)),
        Arg("fps", static_cast<float>(cfg_.sim_fps)),
        // UNNAMED, deliberately -- FormatConverterOp's `in_tensor_name` defaults to "" and this
        // op feeds it directly, so naming the tensor here fails every frame with
        //     Tensor '' not found in message.
        // The V4L2 path works for exactly this reason: V4L2VideoCaptureOp emits unnamed too, and
        // the converter is what puts the name on. tee_tensor_name() still reports "frame",
        // because that is what consumers downstream of the CONVERTER actually see.
        Arg("tensor_name", std::string("")),
        Arg("port", static_cast<int32_t>(cfg_.sim_port)),
        Arg("chunk_bytes", static_cast<int64_t>(cfg_.sim_chunk)),
        Arg("allocator", generator_pool), cfg_.stream);

    auto stamp = app.make_operator<ArrivalStampOp>("arrival_stamp",
        Arg("timing", cfg_.frame_prep_timing), cfg_.stream);

    // The same RGBA8888 passthrough the webcam path uses, for the same two reasons: the critical
    // kernels need a NAMED tensor to get a TensorMap at all, and frame preparation has to be a
    // real stage rather than a structurally-empty chart. Keeping it identical to V4l2Source is
    // deliberate -- it is what makes "sim vs webcam" a comparison of transports rather than of
    // two differently-shaped graphs.
    auto format_converter = app.make_operator<ops::FormatConverterOp>("sim_fc",
        Arg("in_dtype", std::string("rgba8888")), Arg("out_dtype", std::string("rgba8888")),
        Arg("out_tensor_name", std::string("frame")),
        Arg("pool", app.make_resource<UnboundedAllocator>("sim_fc_pool")), cfg_.stream);

    app.add_flow(generator, stamp, { { "output", "input" } });
    app.add_flow(stamp, format_converter, { { "output", "source_video" } });

    HOLOSCAN_LOG_INFO("capture: {}", description());

    // Both attachment points coincide, as on the webcam path: there is one representation of the
    // frame here, so consumers share exactly what the critical path measures.
    return CaptureGraph { format_converter, "tensor", format_converter, "tensor",
        { generator, stamp, format_converter } };
}

int64_t SyntheticSource::wire_bytes() const
{
    return static_cast<int64_t>(width_) * height_ * 4; // RGBA8888
}

int64_t SyntheticSource::source_code() const
{
    return static_cast<int64_t>(Source::kSim);
}

std::string SyntheticSource::description() const
{
    // Names the achieved geometry, not the requested one. When --sim-bytes rounds up to a whole
    // row the two differ, and the number that ends up on the wire is the one worth printing.
    return "synthetic frames over " + cfg_.sim_transport + " (" + std::to_string(width_) + "x"
        + std::to_string(height_) + " RGBA, " + std::to_string(wire_bytes()) + " B @"
        + std::to_string(static_cast<int>(cfg_.sim_fps)) + " fps)";
}

int SyntheticSource::frame_width() const { return width_; }

int SyntheticSource::frame_height() const { return height_; }

// Not Bayer: the generator produces RGBA directly, exactly as the V4L2 op does. -1 says "no CFA
// phase exists here" rather than offering a number a demosaic would happily and wrongly use.
int SyntheticSource::bayer_format() const { return -1; }

// "frame": the critical kernels need a named tensor to get a TensorMap (see the converter above).
std::string SyntheticSource::tee_tensor_name() const { return "frame"; }

} // namespace determinism_lab
