/*
 * Determinism Lab — Stage E knobs.
 *
 * The four determinism knobs are a *configuration layer* over the same pipeline (not separate
 * pipelines): each attaches resources / scheduling policy to the existing operators.
 *
 *   K1  RT priority (SCHED_FIFO) for the critical branch
 *   K2  dedicated, core-pinned Holoscan worker thread per branch (critical vs load)
 *   K3  CUDA green context: reserve an SM partition per branch so the antagonist cannot
 *       occupy the critical branch's SMs
 *   K4  reserved in the wire format, but not implemented and therefore rejected
 *
 * Each knob is independently toggleable at runtime (--knobs) and reported in the metrics
 * sidecar. A requested knob must activate or the run fails before recording; silently degrading a
 * requested configuration produces a mislabeled benchmark.
 */

#ifndef DETERMINISM_LAB_APPS_CRITICAL_UNDER_LOAD_KNOBS_HPP
#define DETERMINISM_LAB_APPS_CRITICAL_UNDER_LOAD_KNOBS_HPP

#include <memory>
#include <string>
#include <vector>

#include <holoscan/holoscan.hpp>
#include <holoscan/core/resources/gxf/cuda_stream_pool.hpp>

namespace determinism_lab {

enum class RuntimeScheduler { kGreedy, kEventBased };
enum class ThreadSchedulingPolicy { kOther, kFifo, kRoundRobin, kDeadline };

struct DeadlineConfig {
    uint64_t runtime_us = 0;
    uint64_t deadline_us = 0;
    uint64_t period_us = 0;
};

struct RoleThreadConfig {
    bool dedicated_pool = false;
    ThreadSchedulingPolicy policy = ThreadSchedulingPolicy::kOther;
    uint32_t priority = 0;
    std::vector<uint32_t> cpus;
    DeadlineConfig deadline;
};

// Runtime configuration of the determinism knobs. Cores/SM-splits default to the risk-spike
// values for the T7000 dGPU (RTX PRO 6000, 188 SMs); run_app.sh overrides per host.
struct KnobConfig {
    bool k1_rt = false;       // RT scheduling priority; K2 owns CPU affinity
    bool k2_threads = false;  // dedicated pinned worker thread per branch
    bool k3_greenctx = false; // CUDA green context (SM partition per branch)
    bool k4_resident = false; // reserved/unimplemented; validate_knob_config rejects true

    int critical_core = 7;    // isolated core for the critical worker(s)
    int load_core = 9;        // isolated core for the load worker(s)
    int dispatcher_core = 5;  // EBS dispatcher core (env-pinned; not a worker core)
    // CPU roles present in THIS process. Distributed critical and AI roles share knob flags but
    // own different workers; validation must not bless an unused core or require an unrelated
    // one. The flag is considered only when its owning knob is enabled.
    bool use_critical_core = false;  // K2 critical worker
    bool use_load_core = false;      // K2 local/AI worker
    bool use_dispatcher_core = false; // K1 EBS dispatcher
    // Green-context SM split (dGPU 188 SMs: [16, 168]). 16 is right for the ROI kernel, which is
    // flat across the whole SM range, and WRONG for N-Body, which needs ~47 on this GPU -- 16
    // costs it 2x even at 16k bodies and ~6x from 64k up. See the reviewed-platform rule in
    // AGENTS.md documents reviewed platform characteristics.
    //
    // Not made kernel-dependent here, because the right value is a property of the GPU as well as
    // the kernel and this default is compiled once for every platform: 47 of 188 SMs has no
    // meaningful analogue on a 48-SM GB10. The launcher passes --critical-sms per host, so the
    // dashboard and run_app.sh already override this; it only applies to a hand-run app that asks
    // for K3 and names no split. If you are doing that with N-Body, name one.
    int critical_sms = 16;
    int load_sms = 168;
    int dev_id = 0;           // CUDA device ordinal for the green context

    bool have_rt_kernel = true; // false on non-RT hosts -> a K1 request is rejected

    // Fine-grained v1 runtime controls. The legacy K1/K2 fields above are translated into these
    // values by the option layer so released commands retain their exact meaning.
    RuntimeScheduler scheduler = RuntimeScheduler::kEventBased;
    double greedy_check_recession_ms = 0.0;
    int scheduler_workers = 3;
    bool ebs_queue_stealing = true;
    bool ebs_worker_postcheck_fastpath = true;
    bool ebs_log_perf_stats = false;
    ThreadSchedulingPolicy dispatcher_policy = ThreadSchedulingPolicy::kOther;
    uint32_t dispatcher_priority = 0;
    int configured_dispatcher_core = -1;
    RoleThreadConfig critical_role;
    RoleThreadConfig load_role;
    int pm_qos_latency_us = -1; // -1 disables the process-scoped request
    std::string critical_flow = "backpressure";
    std::string load_flow = "backpressure";
    int critical_flow_capacity = 1;
    int load_flow_capacity = 1;

    bool any_pinning() const {
        return critical_role.dedicated_pool || load_role.dedicated_pool;
    }
};

// K3 result: green-context-bound stream pools for the two branches. Both fields are null only when
// K3 is off; unsupported requested configurations throw instead of becoming mislabeled runs.
struct GreenContextStreamPools {
    std::shared_ptr<holoscan::CudaStreamPool> critical;
    std::shared_ptr<holoscan::CudaStreamPool> load;
    bool active = false;
};

// Validate every requested knob against the live kernel/GPU/CPU affinity. Every active CPU role
// must name an online CPU available to this process. A role may own a CPU set; CPU sets belonging
// to different roles (including the EBS dispatcher) must be disjoint.
// Throws with an actionable diagnostic when a knob cannot activate. Call before writing the run
// sidecar.
void validate_knob_config(const KnobConfig& cfg);

// K3: build the green-context partitions + per-branch stream pools. Call inside compose()
// BEFORE make_operator so the pools can be passed as Arg("cuda_stream_pool", ...). A requested
// but unrealizable partition throws; it never returns an inactive pool for a requested K3.
GreenContextStreamPools make_green_context_pools(holoscan::Fragment& frag, const KnobConfig& cfg);

// K1 + K2: create dedicated thread pools and (RT-)pin the two branches' operators. Call inside
// compose() AFTER add_flow, once every operator exists.
//   K2 only : each branch on its own pinned worker at default priority (add()).
//   K1      : the critical branch's workers run SCHED_FIFO @ high priority on the isolated core
//             (add_realtime()); the load branch stays default priority on its own core.
// No-op when neither knob is set (ops run on the EBS worker pool as before).
void apply_thread_pinning(holoscan::Fragment& frag, const KnobConfig& cfg,
    const std::vector<std::shared_ptr<holoscan::Operator>>& critical_ops,
    const std::vector<std::shared_ptr<holoscan::Operator>>& load_ops);

// K1: pin the EventBasedScheduler dispatcher via GXF env vars. MUST be called before app.run()
// (the env is read at graph activation). Without it a time-sharing dispatcher can wake the RT
// worker and launder jitter into it (risk-spike finding). No-op unless K1 + RT kernel.
void apply_dispatcher_env(const KnobConfig& cfg);

// K1 supplementary: hold /dev/cpu_dma_latency = 0 open for the process lifetime so cpuidle stays
// out of deep C-states (cc7 exit latency ~10 ms on these cores; risk-spike finding). No-op
// unless validated K1. The fd is intentionally leaked (closing it releases the PM-QoS request).
void apply_pm_qos(const KnobConfig& cfg);

// Publish the validated branch-flow request into this process before compose_graph(). The two
// measured ingress operators use it to configure their receiver capacity/policy; values never
// escape the application process or alter the host environment.
void apply_branch_flow_environment(const KnobConfig& cfg);

// The scheduler EVERY app in the lab runs under. Shared, not copied, because the scheduler is
// part of the measurement apparatus: two builds running different schedulers do not produce
// comparable numbers, however carefully each one is instrumented.
//
// This lived only in critical_path, so critical_path_distributed silently ran Holoscan's default
// GREEDY scheduler. Besides making the two builds incomparable, greedy stops the graph outright
// when nothing is ready yet --
//     "Some entities are waiting for execution, but there are no periodic or async entities
//      to get out of the deadlock"
// -- which is invisible on the HSB hosts (the sensor is already streaming when a consumer role
// attaches) and fatal on the webcam host, whose capture takes longer to start. That is what
// killed the Spark's distributed AI role.
//
// mode "busypoll" (default): keep an idle multi-worker graph responsive without a busy op to
// pump it, or it lags ~2 frame periods. "simple": stock EBS, so the busy-poll cost can be A/B'd
// on identical hardware without a rebuild.
void configure_scheduler(holoscan::Application& app, const KnobConfig& cfg);

ThreadSchedulingPolicy parse_thread_policy(const std::string& value);
const char* thread_policy_name(ThreadSchedulingPolicy value);
std::vector<uint32_t> parse_cpu_set(const std::string& value);
std::string scheduling_json(const KnobConfig& cfg);

}  // namespace determinism_lab

#endif  // DETERMINISM_LAB_APPS_CRITICAL_UNDER_LOAD_KNOBS_HPP
