/*
 * GpuWorkload: the antagonist. Whatever is competing with the critical path for the GPU.
 *
 * WHY THIS EXISTS
 * ---------------
 * Ingest went behind CaptureSource because it was the one axis that genuinely differed between
 * machines. The ANTAGONIST is the other axis that genuinely differs -- between demos rather than
 * between machines -- and it had no interface at all. It was written inline, twice:
 *
 *   critical_path/main.cpp          the load branch inside compose()
 *   critical_path_distributed       AiApp, the same chain in its own process
 *
 * Both hard-coded Depth Anything's preprocessing: which dtypes, how many FormatConverter stages,
 * the resize, the channel order, `dynamic_input_dims`. Swapping in a segmentation model or an LLM
 * meant editing two graphs in two files -- exactly the shape that produced this project's worst
 * defects, where a fix lands on one copy and not the other. The webcam path spent months without
 * a PrepStampOp for precisely that reason.
 *
 * WHAT A WORKLOAD IS, AND IS NOT
 * ------------------------------
 * It is a SINK that consumes frames and burns GPU. Its output is discarded by design: the demo
 * measures what contention does to the critical path, not what the model predicts. That is why
 * the interface returns an optional `result` port at all -- only the depth viewer wants it, and
 * only to show that the antagonist is doing real work rather than idling.
 *
 * It is NOT the critical kernel. That is a different thing with a different contract (it runs ON
 * the measured path, its latency IS the measurement) and it already has its own small factory.
 *
 * WHAT IT MUST NOT DO
 * -------------------
 * Push back on the critical path. Every operator a workload builds must have metadata disabled:
 * with app metadata on, a fan-out, and the multithreaded scheduler, a second branch merging the
 * ingest chain's metadata races MetadataDictionary::update and segfaults intermittently. The
 * factory does this for you rather than trusting each implementation to remember.
 */
#ifndef DETERMINISM_LAB_WORKLOAD_GPU_WORKLOAD_HPP
#define DETERMINISM_LAB_WORKLOAD_GPU_WORKLOAD_HPP

#include <memory>
#include <string>
#include <vector>

#include <holoscan/holoscan.hpp>

namespace determinism_lab {

/*
 * What the workload is handed, and what it needs to know about the frames.
 *
 * The frame-shape fields come from the CaptureSource that produced them -- `bayer_format < 0`
 * means "not Bayer at all, these are RGBA" and `tee_tensor` is what the message names its tensor.
 * A workload that assumed either was how the webcam host's AI branch stayed broken for months
 * ("Tensor '' not found in message", every frame, while the critical path looked healthy).
 */
struct GpuWorkloadConfig {
    holoscan::ArgList stream;      // green-context or explicit stream pool for the LOAD partition
    int pool_blocks = 8;           // in-flight depth; the slowest consumer sets it, not this op

    // The frames arriving at the tee.
    int frame_width = 0;
    int frame_height = 0;
    int bayer_format = -1;         // <0 = already RGBA, no demosaic needed
    std::string tee_tensor;        // tensor name in the incoming message ("" on the bridge path)

    // Model.
    std::string kind = "depth_anything";
    std::string engine_path;
    int input_size = 714;          // resolution the engine runs at = the intensity dial
    // Must match the engine actually loaded; there is no safe universal default, because the two
    // settings fail in opposite ways (rank-3-vs-4 on one side, an nbDims assert on the other).
    bool dynamic_input_dims = true;
};

/*
 * Where to attach it, and what it built.
 *
 * `entry` is where frames go in. `result` is the inference output for a viewer, or null when the
 * workload produces nothing worth showing -- a caller must check rather than assume, since a
 * future workload may be pure load with no output at all.
 */
struct WorkloadGraph {
    std::shared_ptr<holoscan::Operator> entry;
    std::string entry_port;
    std::shared_ptr<holoscan::Operator> result;
    std::string result_port;
    // Everything built, in composition order, so K1/K2 can pin the whole branch. A hand-written
    // list at the call site goes stale the first time a stage is added -- which is how the load
    // branch's pinning silently stopped covering all of it once before.
    std::vector<std::shared_ptr<holoscan::Operator>> operators;
};

class GpuWorkload {
public:
    virtual ~GpuWorkload() = default;

    // Build the chain into `app`; wire `entry` to the frame source yourself.
    virtual WorkloadGraph compose(holoscan::Application& app) = 0;

    // For logs and the run sidecar, e.g. "Depth Anything (TensorRT, 714x714, dynamic)".
    virtual std::string description() const = 0;
};

/*
 * Build the workload named by cfg.kind.
 *
 * Throws std::runtime_error naming what IS available if the kind is unknown, rather than
 * returning null for a caller to dereference.
 */
std::unique_ptr<GpuWorkload> make_gpu_workload(const GpuWorkloadConfig& cfg);

// Which workloads this build offers, for diagnostics and the error message above.
std::string available_workloads();

} // namespace determinism_lab

#endif // DETERMINISM_LAB_WORKLOAD_GPU_WORKLOAD_HPP
