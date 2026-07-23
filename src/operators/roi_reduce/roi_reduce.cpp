#include "roi_reduce.hpp"

#include <stdexcept>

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

    const auto shape = tensor->shape(); // (height, width, 1) uint16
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

    launch_roi_mean(reinterpret_cast<const uint16_t*>(tensor->data()), height, width,
        roi_width_.get(), roi_height_.get(), out_mean, stream);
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
