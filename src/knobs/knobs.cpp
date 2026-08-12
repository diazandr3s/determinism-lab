#include "knobs/knobs.hpp"

#include <fcntl.h>
#include <sched.h>
#include <unistd.h>

#include <cstdint>
#include <cctype>
#include <cstdlib>
#include <cerrno>
#include <cstring>
#include <algorithm>
#include <stdexcept>
#include <string>
#include <sstream>
#include <utility>

#include <cuda_runtime.h>

#include <holoscan/core/resources/gxf/cuda_green_context.hpp>
#include <holoscan/core/resources/gxf/cuda_green_context_pool.hpp>
#include <holoscan/core/resources/gxf/cuda_stream_pool.hpp>
#include <holoscan/core/resources/gxf/system_resources.hpp>  // ThreadPool, SchedulingPolicy

#include "common/cpu_contract.hpp"

namespace determinism_lab {

namespace {

struct GreenContextPlan {
    int sm_count = 0;
    uint32_t min_sm_size = 0;
};

GreenContextPlan resolve_green_context_plan(const KnobConfig& cfg)
{
    if (cfg.critical_sms <= 0 || cfg.load_sms <= 0) {
        throw std::runtime_error("K3: both SM partition sizes must be positive");
    }

    int driver_version = 0;
    const cudaError_t driver_status = cudaDriverGetVersion(&driver_version);
    if (driver_status != cudaSuccess) {
        throw std::runtime_error(std::string("K3: could not query CUDA driver: ")
            + cudaGetErrorString(driver_status));
    }
    if (driver_version < 12040) {
        throw std::runtime_error("K3: CUDA driver >= 12.4 is required (have "
            + std::to_string(driver_version) + ")");
    }

    int sm_count = 0;
    const cudaError_t sm_status
        = cudaDeviceGetAttribute(&sm_count, cudaDevAttrMultiProcessorCount, cfg.dev_id);
    if (sm_status != cudaSuccess) {
        throw std::runtime_error("K3: could not query SM count on CUDA device "
            + std::to_string(cfg.dev_id) + ": " + cudaGetErrorString(sm_status));
    }
    if (cfg.critical_sms > sm_count || cfg.load_sms > sm_count
        || cfg.critical_sms + cfg.load_sms > sm_count) {
        throw std::runtime_error("K3: requested SM split [" + std::to_string(cfg.critical_sms)
            + ", " + std::to_string(cfg.load_sms) + "] exceeds device "
            + std::to_string(cfg.dev_id) + " SM count " + std::to_string(sm_count));
    }

    const std::vector<uint32_t> partitions { static_cast<uint32_t>(cfg.critical_sms),
        static_cast<uint32_t>(cfg.load_sms) };
    const uint32_t leftover
        = static_cast<uint32_t>(sm_count - cfg.critical_sms - cfg.load_sms);
    uint32_t min_sm_size = 0;
    for (const uint32_t candidate : { 16u, 8u, 4u, 2u }) {
        bool ok = true;
        for (const auto partition : partitions) {
            if (partition < candidate || partition % candidate != 0) {
                ok = false;
            }
        }
        if (ok && leftover != 0 && leftover % candidate != 0) {
            ok = false;
        }
        if (ok && holoscan::CudaGreenContextPool::is_partitioning_supported(
                      cfg.dev_id, candidate, partitions)) {
            min_sm_size = candidate;
            break;
        }
    }
    if (min_sm_size == 0) {
        throw std::runtime_error("K3: SM split [" + std::to_string(cfg.critical_sms) + ", "
            + std::to_string(cfg.load_sms) + "] is not realizable on device "
            + std::to_string(cfg.dev_id) + " (" + std::to_string(sm_count) + " SMs)");
    }
    return { sm_count, min_sm_size };
}

void validate_cpu_roles(const KnobConfig& cfg)
{
    std::vector<CpuRole> roles;
    std::vector<std::pair<std::string, std::vector<uint32_t>>> configured_roles;
    if (cfg.use_critical_core) configured_roles.emplace_back("critical", cfg.critical_role.cpus);
    if (cfg.use_load_core) configured_roles.emplace_back("ai", cfg.load_role.cpus);
    for (const auto& entry : configured_roles) {
        for (const uint32_t cpu : entry.second) {
            roles.emplace_back(entry.first, static_cast<int>(cpu));
        }
    }
    if (cfg.use_dispatcher_core && cfg.configured_dispatcher_core >= 0) {
        roles.emplace_back("dispatcher", cfg.configured_dispatcher_core);
    }
    if (roles.empty()) {
        return;
    }
    cpu_set_t cpu_set;
    CPU_ZERO(&cpu_set);
    if (sched_getaffinity(0, sizeof(cpu_set), &cpu_set) != 0) {
        throw std::runtime_error("K1/K2: could not query online/allowed CPUs");
    }
    std::vector<int> available;
    for (int core = 0; core < CPU_SETSIZE; ++core) {
        if (CPU_ISSET(core, &cpu_set)) {
            available.push_back(core);
        }
    }
    validate_cpu_roles_against_online_ids(roles, available);
}

bool is_realtime(ThreadSchedulingPolicy policy)
{
    return policy == ThreadSchedulingPolicy::kFifo
        || policy == ThreadSchedulingPolicy::kRoundRobin
        || policy == ThreadSchedulingPolicy::kDeadline;
}

holoscan::SchedulingPolicy holoscan_policy(ThreadSchedulingPolicy policy)
{
    if (policy == ThreadSchedulingPolicy::kFifo) {
        return holoscan::SchedulingPolicy::kFirstInFirstOut;
    }
    if (policy == ThreadSchedulingPolicy::kRoundRobin) {
        return holoscan::SchedulingPolicy::kRoundRobin;
    }
    if (policy == ThreadSchedulingPolicy::kDeadline) {
        return holoscan::SchedulingPolicy::kDeadline;
    }
    throw std::runtime_error("normal scheduling has no add_realtime policy");
}

void validate_role(const char* name, const RoleThreadConfig& role)
{
    if (!role.dedicated_pool
        && (role.policy != ThreadSchedulingPolicy::kOther || !role.cpus.empty())) {
        throw std::runtime_error(std::string(name)
            + ": policy and affinity require a dedicated operator pool");
    }
    if ((role.policy == ThreadSchedulingPolicy::kFifo
            || role.policy == ThreadSchedulingPolicy::kRoundRobin)
        && (role.priority < 1 || role.priority > 98)) {
        throw std::runtime_error(std::string(name) + ": FIFO/RR priority must be 1..98");
    }
    if (role.policy == ThreadSchedulingPolicy::kDeadline
        && (role.cpus.empty() || role.deadline.runtime_us == 0
            || role.deadline.runtime_us > role.deadline.deadline_us
            || role.deadline.deadline_us > role.deadline.period_us)) {
        throw std::runtime_error(std::string(name)
            + ": Deadline requires affinity and runtime <= deadline <= period");
    }
}

void apply_role(holoscan::Fragment& frag, const char* pool_name, const char* role_name,
    const RoleThreadConfig& role,
    const std::vector<std::shared_ptr<holoscan::Operator>>& ops)
{
    if (!role.dedicated_pool || ops.empty()) {
        return;
    }
    auto pool = frag.make_thread_pool(pool_name, static_cast<int64_t>(ops.size()));
    const bool pin = !role.cpus.empty();
    if (role.policy == ThreadSchedulingPolicy::kOther) {
        pool->add(ops, pin, role.cpus);
    } else {
        for (const auto& op : ops) {
            pool->add_realtime(op, holoscan_policy(role.policy), pin, role.cpus, role.priority,
                role.deadline.runtime_us * 1000ULL, role.deadline.deadline_us * 1000ULL,
                role.deadline.period_us * 1000ULL);
        }
    }
    HOLOSCAN_LOG_INFO("runtime role {}: pool=dedicated policy={} cpus={}", role_name,
        thread_policy_name(role.policy), role.cpus.size());
}

} // namespace

void validate_knob_config(const KnobConfig& cfg)
{
    if (cfg.k4_resident) {
        throw std::runtime_error("K4 is not implemented; refusing to label it active");
    }
    if ((is_realtime(cfg.dispatcher_policy) || is_realtime(cfg.critical_role.policy)
            || is_realtime(cfg.load_role.policy))
        && !cfg.have_rt_kernel) {
        throw std::runtime_error(
            "FIFO, RR, and Deadline controls require a PREEMPT_RT kernel");
    }
    if (cfg.critical_core < 0 || cfg.load_core < 0 || cfg.dispatcher_core < 0) {
        throw std::runtime_error("K1/K2 CPU core indices must be non-negative");
    }
    validate_cpu_roles(cfg);
    validate_role("critical", cfg.critical_role);
    validate_role("ai", cfg.load_role);
    const uint32_t max_role_priority = std::max(
        cfg.critical_role.priority, cfg.load_role.priority);
    if (max_role_priority > 0
        && (cfg.dispatcher_policy != ThreadSchedulingPolicy::kFifo
            && cfg.dispatcher_policy != ThreadSchedulingPolicy::kRoundRobin)) {
        throw std::runtime_error("real-time roles require a real-time dispatcher");
    }
    // Priority equality is retained only by the legacy K1 translation. New structured requests
    // are rejected by the controller unless the dispatcher strictly outranks every worker.
    if (max_role_priority > cfg.dispatcher_priority) {
        throw std::runtime_error("dispatcher priority must not be lower than a worker priority");
    }
    if (cfg.scheduler == RuntimeScheduler::kGreedy
        && (cfg.any_pinning() || cfg.dispatcher_policy != ThreadSchedulingPolicy::kOther
            || cfg.configured_dispatcher_core >= 0)) {
        throw std::runtime_error("Greedy does not support EBS dispatcher or operator-pool controls");
    }
    if (cfg.pm_qos_latency_us < -1 || cfg.pm_qos_latency_us > 1000000) {
        throw std::runtime_error("PM-QoS latency must be disabled or 0..1000000 us");
    }
    const auto valid_flow = [](const std::string& mode, int capacity) {
        return (mode == "backpressure" || mode == "drop_new" || mode == "keep_latest")
            && capacity >= 1 && capacity <= 64 && (mode != "keep_latest" || capacity == 1);
    };
    if (!valid_flow(cfg.critical_flow, cfg.critical_flow_capacity)
        || !valid_flow(cfg.load_flow, cfg.load_flow_capacity)) {
        throw std::runtime_error("invalid branch-flow mode or capacity");
    }
    if (cfg.k3_greenctx) {
        (void)resolve_green_context_plan(cfg);
    }
}

GreenContextStreamPools make_green_context_pools(holoscan::Fragment& frag, const KnobConfig& cfg)
{
    GreenContextStreamPools pools;
    if (!cfg.k3_greenctx) {
        return pools;
    }
    const GreenContextPlan plan = resolve_green_context_plan(cfg);
    // NOTE: green context IS supported on integrated GPUs (verified on the GB10 via the raw
    // driver API). What varies per GPU is the SM *grouping granularity*: the split produces
    // equal groups of >= min_sm_size, so sms_per_partition must be composable from those groups
    // (GB10 gives 16-SM groups -> [16,32] works, [8,40] does not). We rely on the per-host split
    // (aggregator GREENCTX_SMS) + the resolve loop below to pick a realizable min_sm_size.
    // The two partitions must fit on the device.
    const std::vector<uint32_t> partitions { static_cast<uint32_t>(cfg.critical_sms),
        static_cast<uint32_t>(cfg.load_sms) };

    // Two partitions: green context index 0 = critical, index 1 = load. Resource ctors take
    // POSITIONAL args (mirroring the HSDK cuda_green_context example), not Arg(). Use the
    // explicit pool ctor — NOT add_default_green_context_pool(), which ignores sms_per_partition
    // and splits the device evenly by min_sm_size (observed: 47 groups of 4 SMs). Ctor args:
    // (dev_id, flags, num_partitions, sms_per_partition, default_context_index, min_sm_size).
    auto gc_pool = frag.make_resource<holoscan::CudaGreenContextPool>("green_pool",
        static_cast<int32_t>(cfg.dev_id), static_cast<uint32_t>(0), static_cast<uint32_t>(2),
        partitions, static_cast<int32_t>(-1), plan.min_sm_size);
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
        cfg.dev_id, cfg.critical_sms, cfg.load_sms, plan.sm_count);
    return pools;
}

void apply_thread_pinning(holoscan::Fragment& frag, const KnobConfig& cfg,
    const std::vector<std::shared_ptr<holoscan::Operator>>& critical_ops,
    const std::vector<std::shared_ptr<holoscan::Operator>>& load_ops)
{
    if (!cfg.any_pinning() || (critical_ops.empty() && load_ops.empty())) {
        return;
    }
    apply_role(frag, "pool_critical", "critical", cfg.critical_role, critical_ops);
    apply_role(frag, "pool_ai", "ai", cfg.load_role, load_ops);
}

void apply_dispatcher_env(const KnobConfig& cfg)
{
    unsetenv("GXF_EBS_DISPATCHER_CPU_CORE");
    unsetenv("GXF_EBS_DISPATCHER_SCHED_POLICY");
    unsetenv("GXF_EBS_DISPATCHER_SCHED_PRIORITY");
    if (cfg.scheduler != RuntimeScheduler::kEventBased) {
        return;
    }
    if (cfg.configured_dispatcher_core >= 0) {
        const std::string core = std::to_string(cfg.configured_dispatcher_core);
        if (setenv("GXF_EBS_DISPATCHER_CPU_CORE", core.c_str(), 1) != 0) {
            throw std::runtime_error("could not configure the EBS dispatcher CPU");
        }
    }
    if (cfg.dispatcher_policy != ThreadSchedulingPolicy::kOther) {
        const char* policy = cfg.dispatcher_policy == ThreadSchedulingPolicy::kFifo
            ? "SCHED_FIFO" : "SCHED_RR";
        const std::string priority = std::to_string(cfg.dispatcher_priority);
        if (setenv("GXF_EBS_DISPATCHER_SCHED_POLICY", policy, 1) != 0
            || setenv("GXF_EBS_DISPATCHER_SCHED_PRIORITY", priority.c_str(), 1) != 0) {
            throw std::runtime_error("could not configure the EBS dispatcher policy");
        }
    }
}

void apply_pm_qos(const KnobConfig& cfg)
{
    if (cfg.pm_qos_latency_us < 0) {
        return;
    }
    // Holding /dev/cpu_dma_latency open with a 0 target keeps cpuidle out of deep C-states for
    // the process lifetime; closing the fd releases the request, so we deliberately leak it.
    const int fd = open("/dev/cpu_dma_latency", O_WRONLY);
    if (fd < 0) {
        throw std::runtime_error(std::string(
            "K1: could not activate PM QoS through /dev/cpu_dma_latency: ")
            + std::strerror(errno));
    }
    int32_t target = cfg.pm_qos_latency_us;
    const ssize_t written = write(fd, &target, sizeof(target));
    if (written != static_cast<ssize_t>(sizeof(target))) {
        const int saved_errno = written < 0 ? errno : 0;
        close(fd);
        throw std::runtime_error(std::string(
            "could not activate the PM QoS request: ")
            + (saved_errno ? std::strerror(saved_errno) : "short write"));
    }
    HOLOSCAN_LOG_INFO("PM QoS /dev/cpu_dma_latency = {} us.", target);
    // fd intentionally left open for process lifetime.
}

void apply_branch_flow_environment(const KnobConfig& cfg)
{
    const auto publish = [](const char* name, const std::string& value) {
        if (setenv(name, value.c_str(), 1) != 0) {
            throw std::runtime_error(std::string("could not publish branch-flow setting ") + name);
        }
    };
    publish("DETERMINISM_LAB_CRITICAL_FLOW", cfg.critical_flow);
    publish("DETERMINISM_LAB_CRITICAL_FLOW_CAPACITY",
        std::to_string(cfg.critical_flow_capacity));
    publish("DETERMINISM_LAB_AI_FLOW", cfg.load_flow);
    publish("DETERMINISM_LAB_AI_FLOW_CAPACITY", std::to_string(cfg.load_flow_capacity));
}

void configure_scheduler(holoscan::Application& app, const KnobConfig& cfg)
{
    if (cfg.scheduler == RuntimeScheduler::kGreedy) {
        holoscan::ArgList greedy_args;
        greedy_args.add(holoscan::Arg("check_recession_period_ms", cfg.greedy_check_recession_ms));
        app.scheduler(app.make_scheduler<holoscan::GreedyScheduler>("greedy", greedy_args));
        HOLOSCAN_LOG_INFO("scheduler: GreedyScheduler check_recession_period_ms={}",
            cfg.greedy_check_recession_ms);
        return;
    }
    // Busy-poll keeps an idle multi-worker graph responsive without a busy op to pump it (else
    // it lags ~2 frame periods -- the V4L2 source posts no async events between frames). Workers
    // stay awake via queue-stealing so the periodic dispatcher notify keeps firing;
    // min_workers=1 enables it for our workers.
    //
    // worker_thread_number: with the antagonist branch, >1 worker is needed for concurrency, but
    // the multi-worker inter-op handoff adds ~0.5 ms to the critical chain versus a single
    // worker; pinning the chain (K2) recovers it.
    holoscan::ArgList args;
    args.add(holoscan::Arg("worker_thread_number", static_cast<int64_t>(cfg.scheduler_workers)));
    args.add(holoscan::Arg("enable_worker_postcheck_fastpath",
        cfg.ebs_worker_postcheck_fastpath));
    args.add(holoscan::Arg("enable_queue_stealing", cfg.ebs_queue_stealing));
    // Keep Holoscan's stop_on_deadlock default. Finite CountCondition runs rely on it to let the
    // graph terminate after the source reaches N; forcing it off leaves a successful fixed-N
    // measurement alive forever until the smoke/benchmark timeout kills the unit.
    args.add(holoscan::Arg("log_perf_stats", cfg.ebs_log_perf_stats));
    if (cfg.ebs_queue_stealing || cfg.ebs_worker_postcheck_fastpath) {
        args.add(holoscan::Arg("postcheck_fallback_notify_min_workers", static_cast<int64_t>(1)));
        args.add(holoscan::Arg("postcheck_fallback_notify_interval", static_cast<int64_t>(1)));
        args.add(
            holoscan::Arg("postcheck_fallback_notify_min_period_ns", static_cast<int64_t>(10000)));
    }
    app.scheduler(app.make_scheduler<holoscan::EventBasedScheduler>("event-based", args));
    HOLOSCAN_LOG_INFO("scheduler: EventBasedScheduler workers={} queue_stealing={} fastpath={}",
        cfg.scheduler_workers, cfg.ebs_queue_stealing, cfg.ebs_worker_postcheck_fastpath);
}

ThreadSchedulingPolicy parse_thread_policy(const std::string& value)
{
    if (value == "other") return ThreadSchedulingPolicy::kOther;
    if (value == "fifo") return ThreadSchedulingPolicy::kFifo;
    if (value == "rr") return ThreadSchedulingPolicy::kRoundRobin;
    if (value == "deadline") return ThreadSchedulingPolicy::kDeadline;
    throw std::invalid_argument("expected other|fifo|rr|deadline");
}

const char* thread_policy_name(ThreadSchedulingPolicy value)
{
    switch (value) {
    case ThreadSchedulingPolicy::kOther: return "other";
    case ThreadSchedulingPolicy::kFifo: return "fifo";
    case ThreadSchedulingPolicy::kRoundRobin: return "rr";
    case ThreadSchedulingPolicy::kDeadline: return "deadline";
    }
    return "unknown";
}

std::string scheduling_json(const KnobConfig& cfg)
{
    auto cpu_json = [](const std::vector<uint32_t>& cpus) {
        std::ostringstream out;
        out << '[';
        for (size_t index = 0; index < cpus.size(); ++index) {
            if (index) out << ',';
            out << cpus[index];
        }
        out << ']';
        return out.str();
    };
    auto role_json = [&](const RoleThreadConfig& role) {
        std::ostringstream out;
        out << "{\"pool\":\"" << (role.dedicated_pool ? "dedicated" : "shared")
            << "\",\"policy\":\"" << thread_policy_name(role.policy) << "\",\"cpu_set\":"
            << cpu_json(role.cpus);
        if (role.policy == ThreadSchedulingPolicy::kFifo
            || role.policy == ThreadSchedulingPolicy::kRoundRobin) {
            out << ",\"priority\":" << role.priority;
        }
        if (role.policy == ThreadSchedulingPolicy::kDeadline) {
            out << ",\"deadline\":{\"runtime_us\":" << role.deadline.runtime_us
                << ",\"deadline_us\":" << role.deadline.deadline_us
                << ",\"period_us\":" << role.deadline.period_us << '}';
        }
        out << '}';
        return out.str();
    };
    std::ostringstream out;
    out << "{\"schema\":\"determinism-lab/scheduling/v1\",\"scheduler\":{";
    if (cfg.scheduler == RuntimeScheduler::kGreedy) {
        out << "\"type\":\"greedy\",\"greedy\":{\"check_recession_period_ms\":"
            << cfg.greedy_check_recession_ms << "}";
    } else {
        out << "\"type\":\"event_based\",\"event_based\":{\"worker_threads\":"
            << cfg.scheduler_workers << ",\"queue_stealing\":"
            << (cfg.ebs_queue_stealing ? "true" : "false")
            << ",\"worker_postcheck_fastpath\":"
            << (cfg.ebs_worker_postcheck_fastpath ? "true" : "false")
            << ",\"log_perf_stats\":" << (cfg.ebs_log_perf_stats ? "true" : "false")
            << "}";
    }
    out << "},\"dispatcher\":{\"policy\":\"" << thread_policy_name(cfg.dispatcher_policy)
        << "\",\"cpu\":";
    if (cfg.configured_dispatcher_core < 0) out << "null";
    else out << cfg.configured_dispatcher_core;
    if (cfg.dispatcher_policy == ThreadSchedulingPolicy::kFifo
        || cfg.dispatcher_policy == ThreadSchedulingPolicy::kRoundRobin) {
        out << ",\"priority\":" << cfg.dispatcher_priority;
    }
    out << "},\"roles\":{\"critical\":" << role_json(cfg.critical_role)
        << ",\"ai\":" << role_json(cfg.load_role) << "},\"branch_flow\":{"
        << "\"critical\":{\"mode\":\"" << cfg.critical_flow << "\",\"capacity\":"
        << cfg.critical_flow_capacity << "},\"ai\":{\"mode\":\"" << cfg.load_flow
        << "\",\"capacity\":" << cfg.load_flow_capacity << "}},\"pm_qos_latency_us\":";
    if (cfg.pm_qos_latency_us < 0) out << "null";
    else out << cfg.pm_qos_latency_us;
    out << '}';
    return out.str();
}

std::vector<uint32_t> parse_cpu_set(const std::string& value)
{
    std::vector<uint32_t> output;
    if (value.empty()) return output;
    size_t offset = 0;
    while (offset < value.size()) {
        const size_t comma = value.find(',', offset);
        const std::string token = value.substr(offset,
            comma == std::string::npos ? std::string::npos : comma - offset);
        const size_t dash = token.find('-');
        const std::string first_text = token.substr(0, dash);
        const std::string last_text = dash == std::string::npos ? first_text : token.substr(dash + 1);
        if (first_text.empty() || last_text.empty()
            || !std::all_of(first_text.begin(), first_text.end(),
                [](unsigned char character) { return std::isdigit(character); })
            || !std::all_of(last_text.begin(), last_text.end(),
                [](unsigned char character) { return std::isdigit(character); })) {
            throw std::invalid_argument("CPU set must use N or N-M comma-list syntax");
        }
        const unsigned long first = std::stoul(first_text);
        const unsigned long last = std::stoul(last_text);
        if (first > last || last >= CPU_SETSIZE || output.size() + last - first + 1 > 256) {
            throw std::out_of_range("CPU set is reversed, unavailable, or too large");
        }
        for (unsigned long cpu = first; cpu <= last; ++cpu) {
            if (std::find(output.begin(), output.end(), cpu) != output.end()) {
                throw std::invalid_argument("CPU set contains a duplicate CPU");
            }
            output.push_back(static_cast<uint32_t>(cpu));
        }
        if (comma == std::string::npos) break;
        offset = comma + 1;
        if (offset == value.size()) throw std::invalid_argument("CPU set has an empty item");
    }
    return output;
}

}  // namespace determinism_lab
