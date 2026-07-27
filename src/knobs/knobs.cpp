#include "knobs/knobs.hpp"

#include <fcntl.h>
#include <unistd.h>

#include <cstdint>
#include <cstdlib>
#include <string>

#include <cuda_runtime.h>

#include <holoscan/core/resources/gxf/cuda_green_context.hpp>
#include <holoscan/core/resources/gxf/cuda_green_context_pool.hpp>
#include <holoscan/core/resources/gxf/cuda_stream_pool.hpp>
#include <holoscan/core/resources/gxf/system_resources.hpp>  // ThreadPool, SchedulingPolicy

namespace determinism_lab {

GreenContextStreamPools make_green_context_pools(holoscan::Fragment& frag, const KnobConfig& cfg)
{
    GreenContextStreamPools pools;
    if (!cfg.k3_greenctx) {
        return pools;
    }
    // Green Context APIs require CUDA Driver >= 12.4.
    int driver_version = 0;
    if ((cudaDriverGetVersion(&driver_version) != cudaSuccess) || (driver_version < 12040)) {
        HOLOSCAN_LOG_WARN("K3 (green context) needs CUDA driver >= 12.4 (have {}); running "
                          "without SM partitioning.",
            driver_version);
        return pools;
    }
    // NOTE: green context IS supported on integrated GPUs (verified on the GB10 via the raw
    // driver API). What varies per GPU is the SM *grouping granularity*: the split produces
    // equal groups of >= min_sm_size, so sms_per_partition must be composable from those groups
    // (GB10 gives 16-SM groups -> [16,32] works, [8,40] does not). We rely on the per-host split
    // (aggregator GREENCTX_SMS) + the resolve loop below to pick a realizable min_sm_size.
    // The two partitions must fit on the device.
    int sm_count = 0;
    if (cudaDeviceGetAttribute(&sm_count, cudaDevAttrMultiProcessorCount, cfg.dev_id)
        != cudaSuccess) {
        HOLOSCAN_LOG_WARN("K3: could not query SM count on device {}; skipping green context.",
            cfg.dev_id);
        return pools;
    }
    const std::vector<uint32_t> partitions { static_cast<uint32_t>(cfg.critical_sms),
        static_cast<uint32_t>(cfg.load_sms) };
    if (cfg.critical_sms + cfg.load_sms > sm_count) {
        HOLOSCAN_LOG_WARN("K3: requested SM split [{}, {}] exceeds device {} SM count {}; "
                          "skipping green context.",
            cfg.critical_sms, cfg.load_sms, cfg.dev_id, sm_count);
        return pools;
    }

    // Resolve the largest min-SM block size the driver accepts for this partition on this arch:
    // it must divide both partitions and the leftover SMs, and pass is_partitioning_supported().
    const uint32_t leftover = static_cast<uint32_t>(sm_count) - (cfg.critical_sms + cfg.load_sms);
    uint32_t min_sm_size = 0;
    for (const uint32_t candidate : { 16u, 8u, 4u, 2u }) {
        bool ok = true;
        for (const auto p : partitions) {
            if ((p < candidate) || (p % candidate != 0)) {
                ok = false;
            }
        }
        if (ok && (leftover != 0) && (leftover % candidate != 0)) {
            ok = false;
        }
        if (ok
            && holoscan::CudaGreenContextPool::is_partitioning_supported(
                cfg.dev_id, candidate, partitions)) {
            min_sm_size = candidate;
            break;
        }
    }
    if (min_sm_size == 0) {
        HOLOSCAN_LOG_WARN("K3: SM partitioning [{}, {}] not supported on device {} ({} SMs); "
                          "running without green context.",
            cfg.critical_sms, cfg.load_sms, cfg.dev_id, sm_count);
        return pools;
    }

    // Two partitions: green context index 0 = critical, index 1 = load. Resource ctors take
    // POSITIONAL args (mirroring the HSDK cuda_green_context example), not Arg(). Use the
    // explicit pool ctor — NOT add_default_green_context_pool(), which ignores sms_per_partition
    // and splits the device evenly by min_sm_size (observed: 47 groups of 4 SMs). Ctor args:
    // (dev_id, flags, num_partitions, sms_per_partition, default_context_index, min_sm_size).
    auto gc_pool = frag.make_resource<holoscan::CudaGreenContextPool>("green_pool",
        static_cast<int32_t>(cfg.dev_id), static_cast<uint32_t>(0), static_cast<uint32_t>(2),
        partitions, static_cast<int32_t>(-1), min_sm_size);
    auto gc_critical = frag.make_resource<holoscan::CudaGreenContext>(
        "gc_critical", gc_pool, 0, "critical");
    auto gc_load = frag.make_resource<holoscan::CudaGreenContext>("gc_load", gc_pool, 1, "load");
    // CudaStreamPool(dev_id, stream_flags, stream_priority, reserved_size, max_size, green_ctx, id)
    // max_size 24, not 5: frame preparation added three stream-using operators to the critical
    // branch, and an exhausted pool does not fail loudly -- it just refuses to allocate every
    // frame and shows up as huge latency spikes.
    pools.critical = frag.make_resource<holoscan::CudaStreamPool>(
        "sp_critical", 0, 0, 0, 1, 24, gc_critical, "critical");
    pools.load = frag.make_resource<holoscan::CudaStreamPool>(
        "sp_load", 0, 0, 0, 1, 24, gc_load, "load");
    pools.active = true;
    HOLOSCAN_LOG_INFO("K3: green context on device {} — critical={} SMs, load={} SMs (of {}).",
        cfg.dev_id, cfg.critical_sms, cfg.load_sms, sm_count);
    return pools;
}

void apply_thread_pinning(holoscan::Fragment& frag, const KnobConfig& cfg,
    const std::vector<std::shared_ptr<holoscan::Operator>>& critical_ops,
    const std::vector<std::shared_ptr<holoscan::Operator>>& load_ops)
{
    if (!cfg.any_pinning() || critical_ops.empty()) {
        return;
    }
    // K1 and K2 are deliberately ORTHOGONAL so each can be demonstrated on its own:
    //   K1 (RTOS)            = real-time scheduling POLICY (SCHED_FIFO prio 80). No CPU affinity.
    //   K2 (Pin cores/threads) = dedicated per-branch worker threads + CPU affinity. Default prio.
    // K1 alone is genuinely interesting to show: the critical ops get RT priority but the AI
    // branch stays on the shared scheduler workers, so it can still collide with them (this is
    // what produced a 40 ms outlier in the measured knob matrix). K2 is what separates them.
    const bool rt = cfg.k1_rt && cfg.have_rt_kernel;
    const bool pin = cfg.k2_threads;
    if (cfg.k1_rt && !cfg.have_rt_kernel) {
        HOLOSCAN_LOG_WARN("K1 (RTOS) requested but no PREEMPT_RT kernel here; running the "
                          "critical branch at default priority instead.");
    }

    const std::vector<uint32_t> critical_cores = pin
        ? std::vector<uint32_t> { static_cast<uint32_t>(cfg.critical_core) }
        : std::vector<uint32_t> {};

    auto pool_critical = frag.make_thread_pool("pool_critical",
        static_cast<int64_t>(critical_ops.size()));
    if (rt) {
        // SCHED_FIFO @ high priority — one call per op (add_realtime takes a single operator).
        for (const auto& op : critical_ops) {
            pool_critical->add_realtime(op, holoscan::SchedulingPolicy::kFirstInFirstOut,
                /*pin_operator=*/pin, critical_cores, /*sched_priority=*/80);
        }
        HOLOSCAN_LOG_INFO("K1 (RTOS): critical branch SCHED_FIFO prio 80{}.",
            pin ? fmt::format(" + pinned to core {}", cfg.critical_core) : " (no CPU affinity)");
    } else {
        pool_critical->add(critical_ops, /*pin_operator=*/pin, critical_cores);
        HOLOSCAN_LOG_INFO("K2: critical branch on a dedicated worker{} (default priority).",
            pin ? fmt::format(" pinned to core {}", cfg.critical_core) : "");
    }

    // Load branch gets its own pinned worker ONLY under K2 — that separation is exactly what K2
    // means. It never runs RT: the antagonist must not compete at real-time priority.
    if (pin && !load_ops.empty()) {
        auto pool_load = frag.make_thread_pool("pool_load", static_cast<int64_t>(load_ops.size()));
        pool_load->add(load_ops, /*pin_operator=*/true,
            std::vector<uint32_t>{ static_cast<uint32_t>(cfg.load_core) });
        HOLOSCAN_LOG_INFO("K2: AI branch pinned to core {} (off the critical worker).",
            cfg.load_core);
    }
}

void apply_dispatcher_env(const KnobConfig& cfg)
{
    if (!cfg.k1_rt || !cfg.have_rt_kernel) {
        return;
    }
    // Pin the EBS dispatcher off the worker cores and run it RT, so a time-sharing dispatcher
    // cannot wake the RT critical worker late (risk-spike finding). setenv before app.run().
    const std::string core = std::to_string(cfg.dispatcher_core);
    setenv("GXF_EBS_DISPATCHER_CPU_CORE", core.c_str(), 1);
    setenv("GXF_EBS_DISPATCHER_SCHED_POLICY", "SCHED_FIFO", 1);
    setenv("GXF_EBS_DISPATCHER_SCHED_PRIORITY", "80", 1);
    HOLOSCAN_LOG_INFO("K1: EBS dispatcher pinned to core {} (SCHED_FIFO prio 80).",
        cfg.dispatcher_core);
}

void apply_pm_qos(const KnobConfig& cfg)
{
    if (!cfg.k1_rt) {
        return;
    }
    // Holding /dev/cpu_dma_latency open with a 0 target keeps cpuidle out of deep C-states for
    // the process lifetime; closing the fd releases the request, so we deliberately leak it.
    const int fd = open("/dev/cpu_dma_latency", O_WRONLY);
    if (fd < 0) {
        HOLOSCAN_LOG_WARN("K1: could not open /dev/cpu_dma_latency (PM QoS); deep C-state exit "
                          "latency not bounded.");
        return;
    }
    int32_t target = 0;
    if (write(fd, &target, sizeof(target)) != static_cast<ssize_t>(sizeof(target))) {
        HOLOSCAN_LOG_WARN("K1: failed to write PM QoS target to /dev/cpu_dma_latency.");
        close(fd);
        return;
    }
    HOLOSCAN_LOG_INFO("K1: PM QoS /dev/cpu_dma_latency = 0 (deep C-states inhibited).");
    // fd intentionally left open for process lifetime.
}

void configure_scheduler(holoscan::Application& app, const std::string& mode, int workers)
{
    // Busy-poll keeps an idle multi-worker graph responsive without a busy op to pump it (else
    // it lags ~2 frame periods -- the V4L2 source posts no async events between frames). Workers
    // stay awake via queue-stealing so the periodic dispatcher notify keeps firing;
    // min_workers=1 enables it for our workers.
    //
    // worker_thread_number: with the antagonist branch, >1 worker is needed for concurrency, but
    // the multi-worker inter-op handoff adds ~0.5 ms to the critical chain versus a single
    // worker; pinning the chain (K2) recovers it.
    holoscan::ArgList args;
    args.add(holoscan::Arg("worker_thread_number", static_cast<int64_t>(workers)));
    if (mode != "simple") {
        args.add(holoscan::Arg("enable_worker_postcheck_fastpath", true));
        args.add(holoscan::Arg("enable_queue_stealing", true));
        args.add(holoscan::Arg("postcheck_fallback_notify_min_workers", static_cast<int64_t>(1)));
        args.add(holoscan::Arg("postcheck_fallback_notify_interval", static_cast<int64_t>(1)));
        args.add(
            holoscan::Arg("postcheck_fallback_notify_min_period_ns", static_cast<int64_t>(10000)));
    }
    app.scheduler(app.make_scheduler<holoscan::EventBasedScheduler>("event-based", args));
    HOLOSCAN_LOG_INFO("scheduler: EventBasedScheduler mode={} workers={}", mode, workers);
}

}  // namespace determinism_lab
