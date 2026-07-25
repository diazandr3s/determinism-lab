#include "nbody_reflex.hpp"

#include <stdexcept>
#include <string>

#include <gxf/std/tensor.hpp>

#include "operators/roi_reduce/roi_reduce.hpp"

namespace determinism_lab {

namespace {

    inline void cuda_check(cudaError_t result, const char* what)
    {
        if (result != cudaSuccess) {
            throw std::runtime_error(std::string(what) + ": " + cudaGetErrorString(result));
        }
    }

    constexpr float kDt = 0.001F;
    constexpr float kSoftening = 0.1F;

} // anonymous namespace

void NBodyReflexOp::setup(holoscan::OperatorSpec& spec)
{
    spec.input<holoscan::TensorMap>("input");
    spec.output<holoscan::gxf::Entity>("output");
    spec.param(bodies_, "bodies", "Bodies",
        "Number of simulated bodies; work scales as N^2 (the latency dial)", 65536);
    spec.param(roi_width_, "roi_width", "RoiWidth", "ROI width used to seed the sim", 128);
    spec.param(roi_height_, "roi_height", "RoiHeight", "ROI height used to seed the sim", 128);
    spec.param(cuda_stream_pool_, "cuda_stream_pool", "CudaStreamPool",
        "Optional CUDA stream pool (green-context bound for K3 SM partitioning)",
        std::shared_ptr<holoscan::CudaStreamPool>(nullptr));
}

void NBodyReflexOp::start()
{
    const int block = nbody_block_size();
    n_ = bodies_.get();
    if (n_ < block) {
        n_ = block;
    }
    n_padded_ = ((n_ + block - 1) / block) * block;

    const size_t bytes = static_cast<size_t>(n_padded_) * sizeof(float4);
    cuda_check(cudaMalloc(&pos_[0], bytes), "cudaMalloc(nbody pos0)");
    cuda_check(cudaMalloc(&pos_[1], bytes), "cudaMalloc(nbody pos1)");
    cuda_check(cudaMalloc(&vel_, bytes), "cudaMalloc(nbody vel)");
    cuda_check(cudaMalloc(&frame_seed_, sizeof(float)), "cudaMalloc(nbody frame_seed)");
    cuda_check(cudaMalloc(&device_ring_, kRingSize * sizeof(float)), "cudaMalloc(nbody ring)");
    cuda_check(cudaMemset(frame_seed_, 0, sizeof(float)), "cudaMemset(nbody frame_seed)");

    launch_nbody_init(pos_[0], vel_, n_padded_, n_, /*stream=*/0);
    cuda_check(cudaGetLastError(), "nbody_init launch");
    cuda_check(cudaStreamSynchronize(0), "nbody_init sync");
    cur_ = 0;
    ring_index_ = 0;

    // N^2 interactions/frame at ~20 FLOP each -- log it so the run's GPU cost is on the record.
    const double gflop = 20.0 * static_cast<double>(n_padded_) * static_cast<double>(n_padded_)
        / 1.0e9;
    HOLOSCAN_LOG_INFO("NBodyReflexOp: {} bodies (padded {}) => {:.1f} GFLOP per frame", n_,
        n_padded_, gflop);
}

void NBodyReflexOp::stop()
{
    for (auto*& p : pos_) {
        if (p) {
            cudaFree(p);
            p = nullptr;
        }
    }
    if (vel_) {
        cudaFree(vel_);
        vel_ = nullptr;
    }
    if (frame_seed_) {
        cudaFree(frame_seed_);
        frame_seed_ = nullptr;
    }
    if (device_ring_) {
        cudaFree(device_ring_);
        device_ring_ = nullptr;
    }
}

void NBodyReflexOp::compute(holoscan::InputContext& op_input, holoscan::OutputContext& op_output,
    holoscan::ExecutionContext& context)
{
    auto maybe_tensor_map = op_input.receive<holoscan::TensorMap>("input");
    if (!maybe_tensor_map || maybe_tensor_map->empty()) {
        throw std::runtime_error("NBodyReflexOp: no input tensor received");
    }
    const auto& tensor = maybe_tensor_map->begin()->second;

    const cudaStream_t stream = op_input.receive_cuda_stream("input");

    const auto shape = tensor->shape();
    if (shape.size() < 2) {
        throw std::runtime_error("NBodyReflexOp: unexpected input tensor rank");
    }
    const int height = static_cast<int>(shape[0]);
    const int width = static_cast<int>(shape[1]);
    if ((height < roi_height_.get()) || (width < roi_width_.get())) {
        throw std::runtime_error("NBodyReflexOp: image smaller than ROI");
    }

    // 1) Seed from the sensor: same ROI reduction as RoiReduceOp, straight into a device float
    //    (no host round-trip, so the whole critical op stays async on this stream).
    const int64_t itemsize = static_cast<int64_t>(tensor->itemsize());
    if (itemsize == 2) {
        launch_roi_mean(reinterpret_cast<const uint16_t*>(tensor->data()), height, width,
            roi_width_.get(), roi_height_.get(), frame_seed_, stream);
    } else if (itemsize == 1) {
        launch_roi_mean_rgba8(reinterpret_cast<const uint8_t*>(tensor->data()), height, width,
            roi_width_.get(), roi_height_.get(), frame_seed_, stream);
    } else {
        throw std::runtime_error("NBodyReflexOp: unsupported element size "
            + std::to_string(itemsize) + " (expected 2=Bayer u16 or 1=RGBA u8)");
    }

    // 2) One N-body step driven by that seed (the heavy, deterministic part).
    const int next = 1 - cur_;
    launch_nbody_step(
        pos_[cur_], pos_[next], vel_, n_padded_, kDt, kSoftening, frame_seed_, stream);
    cuda_check(cudaGetLastError(), "nbody_step launch");
    cur_ = next;

    // 3) Reduce to a single float so the downstream readback matches the ROI-mean path exactly.
    float* out = device_ring_ + ring_index_;
    ring_index_ = (ring_index_ + 1) % kRingSize;
    launch_nbody_reduce(pos_[cur_], vel_, n_padded_, out, stream);
    cuda_check(cudaGetLastError(), "nbody_reduce launch");

    auto out_message = nvidia::gxf::Entity::New(context.context());
    if (!out_message) {
        throw std::runtime_error("NBodyReflexOp: failed to create output entity");
    }
    auto gxf_tensor = out_message.value().add<nvidia::gxf::Tensor>("reflex_result");
    if (!gxf_tensor) {
        throw std::runtime_error("NBodyReflexOp: failed to add output tensor");
    }
    const nvidia::gxf::Shape out_shape { 1 };
    const auto element_type = nvidia::gxf::PrimitiveType::kFloat32;
    const uint64_t element_size = nvidia::gxf::PrimitiveTypeSize(element_type);
    if (!gxf_tensor.value()->wrapMemory(out_shape, element_type, element_size,
            nvidia::gxf::ComputeTrivialStrides(out_shape, element_size),
            nvidia::gxf::MemoryStorageType::kDevice, out, [](void*) { return nvidia::gxf::Success; })) {
        throw std::runtime_error("NBodyReflexOp: failed to wrap output memory");
    }

    op_output.set_cuda_stream(stream, "output");
    auto result = holoscan::gxf::Entity(std::move(out_message.value()));
    op_output.emit(result, "output");
}

} // namespace determinism_lab
