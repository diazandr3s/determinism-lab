# Holoscan Determinism Lab

Determinism Lab is a tool to benchmark **latency** and **determinism** of systems with NVIDIA GPUs.

> [!WARNING]
>
> Determinism Lab is **meant to be used with AI agents** for setup and device bring-up. Different skills are available in this repository. It has been tested with Claude Opus 5 and GPT 5.6-Sol.
>
> Please set up the Determinism Lab web UI on your laptop or a separate PC, **NOT on the device being benchmarked**, to avoid introducing unwanted processes that might affect the benchmark results.

<img src="images/determinism-lab-front.png" alt="Determinism Lab Frontend" width="800">

<img src="images/determinism-lab-exp.png" alt="Determinism Lab Experiments" width="800">

Determinism Lab can do the following:

- Bring up and probe systems with NVIDIA GPUs, including IGX Thor (T7000 and T5000), Jetson AGX Thor, DGX Spark, and x86 systems with RTX GPUs.
- Compile and set up a sample Holoscan application with a sensor-ingestion path, a predefined hard real-time critical path, a soft real-time path, and visualization, all marked with benchmark waypoints.
- Provide a web UI for configuring and benchmarking Holoscan applications on different devices.
- Enable different runtime configurations at the OS, Holoscan, and GPU levels and compare their effects on latency and determinism.
- Run benchmark experiments in bulk across different configurations and devices and generate a comparison table.

The sample Holoscan application is a classic camera pipeline with configurable options. See [How to use the UI](#how-to-use-the-ui) to learn how to adjust them.

<img src="images/determinism-lab-app.png" alt="Determinism Lab Ref App" width="800">

Four primary spans are benchmarked for the sample application:

1. **Source to Memory**, available only for HSB and simulated input sources. The HSB
   value crosses device and host clocks, so the UI treats it as a diagnostic observation.
2. **Frame Prep**, measured with CUDA events from the post-receiver dependency through completed
   input conversion and preparation. It includes queueing, contention, and stream-idle time; it
   is the completion span, not active-kernel duration.
3. **Critical Path**, from the post-receiver host boundary to the synchronized critical
   result.
4. **AI Path**, for inputs admitted by the optional AI branch; admission drops are
   reported separately.

The UI keeps lower-level host enqueue/result timing under **Technical details**. Those diagnostics
are useful for investigation, but they are not additional headline measurements.

Each span can be benchmarked over a specific number of frames using the following metrics:

- Latency: p50 (median), mean, p99, and maximum.
- Determinism: standard deviation and absolute jitter (maximum latency minus minimum latency).

You can also bring your own custom application with the agent skills described below.

## Getting started with agents

Open this repository in your coding agent and try the following prompts.

### Setting up Determinism Lab web UI

```text
Set up Determinism Lab web UI on my PC. Keep the UI dashboard running.
```

This will set up the web UI on your laptop or PC. You can then manually add devices to benchmark, but you will need to use an agent to set them up later.

### Onboard a new device to benchmark

For example, to onboard an IGX Thor T7000:

```text
Set up Determinism Lab on this PC and onboard my IGX Thor T7000 at <IP address>. Use username: <username>. And let me know if you need ssh key configuration to access it. For the input source, use the Holoscan Sensor Bridge connected to it.
```

This will first set up the web UI on your local PC. The agent will then probe the T7000, prompt you to configure appropriate SSH access if needed, prepare the necessary Docker images, run smoke tests, and compile the reference application.

> [!WARNING]
>
> Agents will try to lock the device's GPU SM and memory clocks to around 90% of their maximum frequencies. This improves stability and helps produce reproducible benchmark results.

### Use an agent to run a benchmark and export the results

> [!NOTE]
>
> Benchmarking is more convenient through the web UI, but it can also be performed through agent prompts.

Study the effects of Linux real-time scheduling, the Holoscan scheduler, and operator placement:

```text
Run two experiments on my T7000, each for 20,000 frames, using the workload currently selected in the UI. Compare EventBasedScheduler with a FIFO-90 dispatcher on CPU 5 and a dedicated FIFO-80 critical role on CPU 7 against the normal-policy shared-worker baseline. Set PM-QoS to zero in the tuned point and change no other setting.
```

Graphics on versus off:

```text
Use HSB with RoCE on my T7000 for 4K input at 60 FPS, disable
graphics, run both reference applications three times for 2,000 frames, restore graphics,
and export the verified bundle.
```

Single-process versus distributed applications:

```text
Benchmark V4L2 on my T7000 with graphics disabled. Compare the single-process
and distributed applications with three 2,000-frame runs, then export and verify the results.
```

### Redeploy in case of change

When you customize the application code or run scripts, refresh the deployment on the device:

```text
Refresh my existing T7000 deployment from the current code, rebuild the reference applications,
and run the load smoke tests.
```

### Repair a deployment

Repair may be needed after changing Docker images on the device. It does not require modifying a
running dashboard.

```text
Repair and requalify my existing T7000 Determinism Lab setup. Preserve all benchmark results.
```

The agent previews the required work first, reuses current artifacts where possible, and asks
before downloads or replacement operations.

### Bringing another Holoscan application

> [!WARNING]
>
> Experimental.

```text
Add my Holoscan application at <path> to Determinism Lab. Inspect it first and
propose useful measurement points before editing anything.
```

The agent creates an isolated branch/worktree, validates a no-overwrite instrumentation plan,
patches only owner-approved endpoints, and verifies the resulting artifact before the dashboard
displays it.

### Teardown

```text
Teardown determinism lab on my T7000.
```

Agent deletes images, running services and artefacts related to Determinism Lab. Results are preserved.

## How to use the UI

The **Home** page lists all devices and their statuses.

The **Hosts** page contains tabs for all onboarded devices, with one tab per device. Each device tab contains the application graph, application configuration, runtime configuration, real-time measurement section, and log section.

> [!WARNING]
>
> Continuous logging can affect benchmark results. Use logging only for manual debugging.

The **Experiments** page lists all registered experiments, as described below.

You can adjust the following configurations for the sample application in a host tab:

| Component | Options |
| --- | --- |
| Input source | HSB, USB, simulated |
| Transport | RoCE, CoE, LinuxReceiverOp, V4L2, and network transports (UDP and TCP) |
| Critical path | ROI mean, tunable N-Body |
| AI workload | Depth Anything V3, tunable backbone size and input resolution |

The following runtime configurations can be adjusted in a host tab:

| Component | Options |
| --- | --- |
| OS and kernel | Verified PREEMPT_RT availability and process-scoped PM-QoS latency target |
| Holoscan scheduler | GreedyScheduler or EventBasedScheduler; EBS worker count, queue stealing, post-check fast path, and performance logging |
| EBS dispatcher | Normal, SCHED_FIFO, or SCHED_RR policy; priority and CPU affinity |
| Operator roles | Shared or dedicated critical/AI pools; normal, FIFO, RR, or Deadline policy; priority, CPU set, and Deadline timing |
| Branch flow | Backpressure, drop-new, or keep-latest input behavior with bounded capacity |
| Graphical Desktop | ON or temporarily OFF for a run; the device returns to ON afterward |
| Topology | Single-process or distributed UCXX topology |
| CUDA | CUDA Green Context with a coarse exploration slider and exact critical-SM input |

The UI keeps the common choices visible in **Runtime Settings**. Use the advanced gears for
operator and scheduler details. **Input & Workload** holds the source, viewers, and workloads.
FIFO, RR, and Deadline
choices are available only after the device has reported a PREEMPT_RT kernel. Every run records
the requested settings and inspects the live dispatcher and worker threads before measurement.
If a request cannot be verified, startup fails, the managed processes are stopped, and the
sidecar and full log retain the diagnostic evidence. Kernel admission still has final authority:
for example, a device may report PREEMPT_RT yet reject SCHED_DEADLINE with `EPERM` because of its
runtime or cgroup policy.

Drop-new and keep-latest are one deliberate exception: they may run for exploration, but remain
**Experimental** until their offered/accepted/dropped/depth counters are observable. Their results
cannot be promoted to comparison-grade evidence.

Benchmarks can be run in two modes:

1. **Real-time mode**: The corresponding host tab displays real-time curves and metrics. **The live metrics stream and periodic device probes introduce some runtime overhead.** Use **Load log** for a capped on-screen preview while debugging. After you stop the run, **Download full log** retrieves the complete log from that latest dashboard-launched run (up to the 32 MiB safety limit). Full-log downloads are blocked while a live run or benchmark is active, so they cannot disturb a measurement.
2. **Register experiments and run them in bulk**: Register experiments across different configurations, devices, or both. All registered experiments appear on the **Experiments** page, where you can run them in bulk. Host controls are temporarily locked for the complete queue; use the **Experiments** page to view progress or stop it. **Live SSH monitoring is paused during each fixed-sample capture.** The application continues measuring and writing its fixed-sample evidence, while live curves freeze and show **Live monitoring paused**. A capture interrupted with **Stop** is reported as **Aborted**, separately from an operational failure.

## Useful manual commands

### Start the dashboard on your laptop

```python
python -m labctl dashboard
```

The dashboard prints a loopback URL. Keep that terminal open and stop it with Ctrl-C.

### Run repository tests

```python
python tools/run_tests.py --group all
```

### Preview or apply device cleanup

```python
python -m labctl --json teardown <device> --remove-builds --remove-engines --remove-image
python -m labctl --json teardown <device> --remove-builds --remove-engines --remove-image --apply
```

Add `--remove-deployment` only when you want to uninstall the target checkout. Add
`--remove-clock-service --approve-sudo` only after reviewing the clock-restoration limits printed
by the agent.

## More commands

For advanced options, use `python -m labctl --help` or append `--help` to the relevant subcommand.
