/*
 * V4L2 / USB webcam ingest. The DGX Spark's baseline front-end, and the one an x86 box would
 * almost certainly reuse unchanged -- which is the point of the interface.
 *
 * Shape: V4L2VideoCaptureOp -> ArrivalStampOp (t1) -> FormatConverterOp (RGBA8888).
 *
 * There is no demosaic here and no CSI unpack: the capture op already hands back RGBA. So
 * preparation work on this platform is the format conversion alone, while HSB queues unpack,
 * optical-black correction and demosaic. The t1->tf metric ends at asynchronous enqueue, so it
 * exposes host hand-off differences but does not by itself measure completed GPU preparation.
 *
 * NOTE ON t1: the webcam gives no hardware timestamp, so ArrivalStampOp stamps t1 on the host
 * as the frame lands. There is no t0 at all, which is why photon->memory is legitimately
 * unavailable on this platform rather than merely missing.
 */
#include "capture/v4l2_source.hpp"

#include <holoscan/operators/format_converter/format_converter.hpp>
#include <holoscan/operators/v4l2_video_capture/v4l2_video_capture.hpp>

#include "common/metrics_wire.hpp"
#include "operators/arrival_stamp/arrival_stamp.hpp"

namespace determinism_lab {

CaptureGraph V4l2Source::compose(holoscan::Application& app)
{
    using namespace holoscan;

    // The V4L2 op converts MJPG to RGBA internally. 1080p30 needs MJPG: uncompressed YUYV caps
    // around 5 fps at this resolution over USB, which would make the front-end, not the GPU,
    // the thing being measured.
    auto source = app.make_operator<ops::V4L2VideoCaptureOp>("v4l2", cfg_.condition,
        Arg("device", cfg_.video_device),
        Arg("width", static_cast<uint32_t>(cfg_.video_width)),
        Arg("height", static_cast<uint32_t>(cfg_.video_height)),
        Arg("frame_rate", cfg_.video_fps), Arg("pixel_format", cfg_.video_format),
        Arg("allocator", app.make_resource<UnboundedAllocator>("v4l2_pool")));

    auto stamp = app.make_operator<determinism_lab::ArrivalStampOp>("arrival_stamp",
        Arg("timing", cfg_.frame_prep_timing), cfg_.stream);

    // RGBA8888 passthrough into a NAMED tensor: the downstream kernels take a TensorMap, and an
    // unnamed tensor does not give them one.
    auto format_converter = app.make_operator<ops::FormatConverterOp>("v4l2_fc",
        Arg("in_dtype", std::string("rgba8888")), Arg("out_dtype", std::string("rgba8888")),
        Arg("out_tensor_name", std::string("frame")),
        Arg("pool", app.make_resource<UnboundedAllocator>("v4l2_fc_pool")), cfg_.stream);

    app.add_flow(source, stamp, { { "signal", "input" } });
    app.add_flow(stamp, format_converter, { { "output", "source_video" } });

    // Both attachment points are the same operator here: there is only one representation of
    // the frame on this path, so consumers share exactly what the critical path measures.
    return CaptureGraph { format_converter, "tensor", format_converter, "tensor",
        { source, stamp, format_converter } };
}

int64_t V4l2Source::wire_bytes() const
{
    // RGBA8888 at capture resolution. The consumer roles used to assume a packed 4K Bayer frame
    // (16.5 MB) regardless of front-end, which is both wrong and 2x larger than reality here.
    return static_cast<int64_t>(cfg_.video_width) * cfg_.video_height * 4;
}

int64_t V4l2Source::source_code() const
{
    return static_cast<int64_t>(Source::kUsb);
}

std::string V4l2Source::description() const
{
    return "V4L2 capture (USB webcam, " + std::to_string(cfg_.video_width) + "x"
        + std::to_string(cfg_.video_height) + " " + cfg_.video_format + ")";
}

int V4l2Source::frame_width() const { return cfg_.video_width; }

int V4l2Source::frame_height() const { return cfg_.video_height; }

// Not Bayer at all -- the V4L2 op hands over RGBA. -1 says "no CFA phase exists here" rather than
// offering a number a demosaic would happily and wrongly use.
int V4l2Source::bayer_format() const { return -1; }

// "frame", because the critical kernels here need a named tensor to get a TensorMap at all (see
// the FormatConverterOp above). Consumers must ask rather than assume the default "".
std::string V4l2Source::tee_tensor_name() const { return "frame"; }

} // namespace determinism_lab
