#include "roi_reduce.hpp"

#include <stdexcept>
#include <string>

#include <gxf/std/tensor.hpp>

namespace determinism_lab {

namespace {

    inline void cuda_check(cudaError_t result, const char* what)
    {
        if (result != cudaSuccess) {
            throw std::runtime_error(
                std::string(what) + ": " + cudaGetErrorString(result));
        }
    }

} // anonymous namespace

void RoiReduceOp::setup(holoscan::OperatorSpec& spec)
{
    spec.input<holoscan::TensorMap>("input");
    spec.output<holoscan::gxf::Entity>("output");
    spec.param(roi_width_, "roi_width", "RoiWidth", "ROI width in pixels", 128);
    spec.param(roi_height_, "roi_height", "RoiHeight", "ROI height in pixels", 128);
    // Optional green-context-bound stream pool (K3). Default null => receive_cuda_stream()
    // returns a stream inherited from upstream, exactly as before.
    spec.param(cuda_stream_pool_, "cuda_stream_pool", "CudaStreamPool",
        "Optional CUDA stream pool (green-context bound for K3 SM partitioning)",
        std::shared_ptr<holoscan::CudaStreamPool>(nullptr));
}

void RoiReduceOp::start()
{
    cuda_check(cudaMalloc(&device_ring_, kRingSize * sizeof(float)),
        "cudaMalloc(RoiReduceOp ring)");
    ring_index_ = 0;
}

void RoiReduceOp::stop()
{
    if (device_ring_) {
        cudaFree(device_ring_);
        device_ring_ = nullptr;
    }
}

void RoiReduceOp::compute(holoscan::InputContext& op_input, holoscan::OutputContext& op_output,
    holoscan::ExecutionContext& context)
{
    auto maybe_tensor_map = op_input.receive<holoscan::TensorMap>("input");
    if (!maybe_tensor_map || maybe_tensor_map->empty()) {
        throw std::runtime_error("RoiReduceOp: no input tensor received");
    }
    const auto& tensor = maybe_tensor_map->begin()->second;

    // This operator's CUDA stream; upstream work is synchronized into it.
    const cudaStream_t stream = op_input.receive_cuda_stream("input");

    // Two input formats are supported so the same critical op measures both branches:
    //   HSB path : single-channel Bayer uint16, shape (height, width, 1), 2 bytes/elem.
    //   V4L2 path: RGBA8888 uint8,             shape (height, width, 4), 1 byte/elem.
    const auto shape = tensor->shape(); // (height, width, channels)
    if (shape.size() < 2) {
        throw std::runtime_error("RoiReduceOp: unexpected input tensor rank");
    }
    const int height = static_cast<int>(shape[0]);
    const int width = static_cast<int>(shape[1]);
    if ((height < roi_height_.get()) || (width < roi_width_.get())) {
        throw std::runtime_error("RoiReduceOp: image smaller than ROI");
    }

    float* out_mean = device_ring_ + ring_index_;
    ring_index_ = (ring_index_ + 1) % kRingSize;

    // Dispatch on (element size, channel count). Bayer u16 and demosaiced RGBA16 have the SAME
    // itemsize, so keying on itemsize alone silently reads RGBA16 with a single-channel stride
    // and produces a plausible but wrong number -- exactly the kind of bug that never announces
    // itself.
    const int channels = (shape.size() >= 3) ? static_cast<int>(shape[2]) : 1;
    const int64_t itemsize = static_cast<int64_t>(tensor->itemsize());
    if (itemsize == 2 && channels == 4) {
        launch_roi_mean_rgba16(reinterpret_cast<const uint16_t*>(tensor->data()), height, width,
            roi_width_.get(), roi_height_.get(), out_mean, stream);
    } else if (itemsize == 2) {
        launch_roi_mean(reinterpret_cast<const uint16_t*>(tensor->data()), height, width,
            roi_width_.get(), roi_height_.get(), out_mean, stream);
    } else if (itemsize == 1) {
        launch_roi_mean_rgba8(reinterpret_cast<const uint8_t*>(tensor->data()), height, width,
            roi_width_.get(), roi_height_.get(), out_mean, stream);
    } else {
        throw std::runtime_error("RoiReduceOp: unsupported element size "
            + std::to_string(itemsize) + " channels=" + std::to_string(channels)
            + " (expected u16x1 Bayer, u16x4 RGBA16, or u8x4 RGBA8)");
    }
    cuda_check(cudaGetLastError(), "roi_mean kernel launch");

    // Wrap the result in a single-element float32 device tensor.
    auto out_message = nvidia::gxf::Entity::New(context.context());
    if (!out_message) {
        throw std::runtime_error("RoiReduceOp: failed to create output entity");
    }
    auto gxf_tensor = out_message.value().add<nvidia::gxf::Tensor>("roi_mean");
    if (!gxf_tensor) {
        throw std::runtime_error("RoiReduceOp: failed to add output tensor");
    }
    const nvidia::gxf::Shape out_shape { 1 };
    const auto element_type = nvidia::gxf::PrimitiveType::kFloat32;
    const uint64_t element_size = nvidia::gxf::PrimitiveTypeSize(element_type);
    if (!gxf_tensor.value()->wrapMemory(out_shape, element_type, element_size,
            nvidia::gxf::ComputeTrivialStrides(out_shape, element_size),
            nvidia::gxf::MemoryStorageType::kDevice, out_mean,
            [](void*) { return nvidia::gxf::Success; })) {
        throw std::runtime_error("RoiReduceOp: failed to wrap output memory");
    }

    op_output.set_cuda_stream(stream, "output");
    auto result = holoscan::gxf::Entity(std::move(out_message.value()));
    op_output.emit(result, "output");
}

} // namespace determinism_lab
