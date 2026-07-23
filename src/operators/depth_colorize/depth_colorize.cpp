#include "depth_colorize.hpp"

#include <stdexcept>

#include <gxf/std/tensor.hpp>

namespace determinism_lab {

namespace {

    inline void cuda_check(cudaError_t result, const char* what)
    {
        if (result != cudaSuccess) {
            throw std::runtime_error(std::string(what) + ": " + cudaGetErrorString(result));
        }
    }

} // anonymous namespace

void DepthColorizeOp::setup(holoscan::OperatorSpec& spec)
{
    spec.input<holoscan::TensorMap>("input");
    spec.output<holoscan::gxf::Entity>("output");
}

void DepthColorizeOp::start()
{
    cuda_check(cudaMalloc(&minmax_scratch_, 2 * sizeof(float)),
        "cudaMalloc(DepthColorizeOp minmax)");
    ring_index_ = 0;
    allocated_pixels_ = 0;
}

void DepthColorizeOp::stop()
{
    for (int i = 0; i < kRingSize; ++i) {
        if (device_ring_[i]) {
            cudaFree(device_ring_[i]);
            device_ring_[i] = nullptr;
        }
    }
    if (minmax_scratch_) {
        cudaFree(minmax_scratch_);
        minmax_scratch_ = nullptr;
    }
}

void DepthColorizeOp::compute(holoscan::InputContext& op_input, holoscan::OutputContext& op_output,
    holoscan::ExecutionContext& context)
{
    auto maybe_tensor_map = op_input.receive<holoscan::TensorMap>("input");
    if (!maybe_tensor_map || maybe_tensor_map->empty()) {
        throw std::runtime_error("DepthColorizeOp: no input tensor received");
    }
    // Depth Anything output is named "inference_output"; take the first tensor.
    const auto& tensor = maybe_tensor_map->begin()->second;

    const cudaStream_t stream = op_input.receive_cuda_stream("input");

    const auto shape = tensor->shape(); // e.g. (1, 518, 518) float32
    const int rank = static_cast<int>(shape.size());
    if (rank < 2) {
        throw std::runtime_error("DepthColorizeOp: unexpected input tensor rank");
    }
    const int height = static_cast<int>(shape[rank - 2]);
    const int width = static_cast<int>(shape[rank - 1]);
    const int n = height * width;

    // Lazily size the RGBA ring on the first frame (once we know H*W).
    if (allocated_pixels_ != n) {
        for (int i = 0; i < kRingSize; ++i) {
            if (device_ring_[i]) {
                cudaFree(device_ring_[i]);
                device_ring_[i] = nullptr;
            }
            cuda_check(cudaMalloc(&device_ring_[i], static_cast<size_t>(n) * 4),
                "cudaMalloc(DepthColorizeOp rgba ring)");
        }
        allocated_pixels_ = n;
    }

    uint8_t* out_rgba = device_ring_[ring_index_];
    ring_index_ = (ring_index_ + 1) % kRingSize;

    launch_depth_colorize(
        reinterpret_cast<const float*>(tensor->data()), n, out_rgba, minmax_scratch_, stream);
    cuda_check(cudaGetLastError(), "depth_colorize kernel launch");

    // Wrap the RGBA8888 result as an (H, W, 4) uint8 device tensor named "image";
    // HolovizOp auto-detects it as an RGBA image.
    auto out_message = nvidia::gxf::Entity::New(context.context());
    if (!out_message) {
        throw std::runtime_error("DepthColorizeOp: failed to create output entity");
    }
    auto gxf_tensor = out_message.value().add<nvidia::gxf::Tensor>("image");
    if (!gxf_tensor) {
        throw std::runtime_error("DepthColorizeOp: failed to add output tensor");
    }
    const nvidia::gxf::Shape out_shape { height, width, 4 };
    const auto element_type = nvidia::gxf::PrimitiveType::kUnsigned8;
    const uint64_t element_size = nvidia::gxf::PrimitiveTypeSize(element_type);
    if (!gxf_tensor.value()->wrapMemory(out_shape, element_type, element_size,
            nvidia::gxf::ComputeTrivialStrides(out_shape, element_size),
            nvidia::gxf::MemoryStorageType::kDevice, out_rgba,
            [](void*) { return nvidia::gxf::Success; })) {
        throw std::runtime_error("DepthColorizeOp: failed to wrap output memory");
    }

    op_output.set_cuda_stream(stream, "output");
    auto result = holoscan::gxf::Entity(std::move(out_message.value()));
    op_output.emit(result, "output");
}

} // namespace determinism_lab
