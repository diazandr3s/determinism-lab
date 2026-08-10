# Holoscan Determinism Lab

Determinism Lab helps you answer two practical questions about a Holoscan application:

1. How long does each frame take to travel through the measured path?
2. How consistently does that time repeat across frames, runs, devices, and configurations?

It runs a local browser dashboard on your laptop or workstation and controls NVIDIA Linux targets
over key-based OpenSSH. The controller can be Windows, macOS, or Linux; CUDA and Docker are needed
on measured targets, not on the controller.

## 1. What is Determinism Lab?

The lab records a fixed number of frames, validates every record, and reports latency distributions
such as p50, p90, p99, mean, standard deviation, and absolute jitter. It also records the effective
configuration and component identities so two results can be compared honestly.

```text
Windows / macOS / Linux controller
          │
          ├── local dashboard and result store
          └── key-based OpenSSH
                       │
              NVIDIA Linux target
              ├── Holoscan application
              ├── HSB, V4L2, or synthetic input
              └── validated timing records
```

The main comparison metric is **Critical Host Path**: the same-host-clock duration from the
receiver observation to the synchronized critical result. HSB Sensor Readout is also
comparison-grade because both endpoints use the sensor's FPGA clock. HSB source-to-host timing is
an experimental cross-clock observation, and V4L2 provides no source-side timestamp.

| Part | Supported choices |
|---|---|
| Controller | Windows 11, current macOS, or Linux; Python 3.11–3.14; Git; OpenSSH; current browser |
| Target | T7000, T5000, DGX Spark, or an explicitly configured experimental NVIDIA Linux target |
| Input | Holoscan Sensor Bridge, USB/V4L2 camera, or synthetic frames |
| Reference app | Single-process or distributed UCXX Critical Path application |
| Custom app | Owner-reviewed C++ or Python Holoscan application with host-span instrumentation |

The lab does not install drivers, Docker, NVIDIA Container Toolkit, firmware, or OS packages. It
also does not turn synthetic timing into sensor latency or compare metrics with different endpoint
semantics.

### Controller and target

- The **controller** runs the agent, `labctl`, dashboard, and local result store.
- The **target** runs the measured Holoscan application under the controller's supervision.
- Reference application source is already in `src/apps/`; users do not provide an application path.
- A **custom application path** is a local Git workspace that an agent inspects before proposing
  measurement points. Remote execution uses a separately prepared, clean Git workspace on the
  target; the lab does not upload arbitrary applications or execute caller-provided shell text.

## 2. Getting started with agents

Open this repository in Codex or Claude and describe the outcome you want. You do not need to know
skill names or individual setup commands.

Skills have one source of truth in `.agents/skills/`. Codex reads that directory directly;
`.claude/skills/` contains generated pointer files. They are small files instead of symlinks so a
normal Windows checkout works without Developer Mode or elevated symlink privileges.

For a new controller and device:

```text
Set up Determinism Lab on this computer and onboard my T7000 at
field@192.0.2.20 using its USB camera.
```

For a benchmark:

```text
Benchmark V4L2 on my T7000 with graphics disabled. Compare the single-process
and distributed applications with three 2,000-frame runs, then export and verify the results.
```

For another Holoscan application:

```text
Add my Holoscan application at <path> to Determinism Lab. Inspect it first and
propose useful measurement points before editing anything.
```

For a failure:

```text
Diagnose why my device is not ready. Preserve the first error and do not make
changes until you have shown me the proposed fix.
```

The repository skills guide the agent through the same sequence every time:

1. Inspect the checkout and controller without changing them.
2. Check controller and target prerequisites.
3. Probe the SSH target, immutable device identity, platform, and requested source.
4. Show the exact planned mutations.
5. Ask only for approvals needed by those mutations.
6. Deploy, build, configure clocks, and run both synthetic smoke topologies.
7. Verify current readiness and report either success or the first actionable failure.

Downloads, sudo/service changes, image replacement, and adoption of an existing target directory
are separate approvals. An agent must not infer them from a prompt, device name, or command output.

## 3. Example workflows

### Add a known device

Use an OpenSSH alias when one is configured; `user@IP` also works.

```text
Onboard my T7000 at SSH target lab-t7000 as "Demo T7000". Use V4L2.
Inspect it first and ask for any approval you need.
```

The agent verifies SSH and identity before registration, resolves the reviewed T7000 build and
clock profile, deploys the repository, builds both reference applications and DA3 engines, and
runs loaded synthetic smoke. A newly registered but incomplete device is shown as **Onboarding
required**, not **Unreachable**.

### Add an unfamiliar NVIDIA target

```text
Assess and onboard the NVIDIA x86 Linux target field@192.0.2.30 as "Lab x86".
Use synthetic input and detect everything you can without guessing platform values.
```

If no reviewed platform matches, the agent reports the observed hardware and asks the platform
owner for the exact GPU mode, engine target, Hololink setting, CUDA architecture, and clock policy.
The device remains experimental until those values and its measurement conditions are reviewed.

### Compare a physical input

```text
Qualify the USB camera on "Demo T7000". Use its recorded V4L2 mode, disable
graphics, run both reference applications three times for 2,000 frames, restore graphics,
and export the verified bundle.
```

The agent records one exact camera node, format, resolution, and discrete frame rate. It preserves
the initial GDM state, verifies the requested state before and after capture, and restores the
initial state even after a failure. HSB follows the same two-topology baseline but also requires a
stable, owner-approved link and PTP topology.

### Compare graphics enabled and disabled

```text
Run the same synthetic DA3-BASE benchmark twice on "Demo T7000": once with
graphics enabled and once disabled. Keep every other setting identical and investigate tails.
```

Graphics state is treated as an explicit experimental axis. Application viewers are a separate
axis and must not be inferred from whether GDM is active.

### Add measurement points to another application

```text
Add my Holoscan app at <path>. Propose spans that answer where latency is spent,
including their exact endpoints, clock, sample correlation, and included work. Wait for my
confirmation before editing.
```

The first integration supports finite, same-process, host-monotonic spans with stable sample IDs.
The agent creates an isolated branch/worktree, validates a no-overwrite instrumentation plan,
patches only owner-approved endpoints, and verifies the resulting artifact before the dashboard
displays it. CUDA-event, multi-process, multi-host, or mixed-clock spans require a separate design.

### Share results

Share the verified ZIP, not screenshots or loose CSV files. The bundle contains requested and
effective settings, qualification, raw evidence, provenance, and checksums. Do not share the local
registry, SSH configuration, credentials, addresses, hardware serials, downloaded models, or
TensorRT engines.

## 4. Troubleshooting and manual commands

### Understand device status

| Status | Meaning | Next action |
|---|---|---|
| Unreachable | The immediate BatchMode SSH probe failed | Check alias, key, port, jump host, and target power |
| Onboarding required | SSH and identity work, but one or more setup stages are incomplete | Run or resume `labctl onboard` |
| Ready | Current deployment, builds, clocks, engines, and loaded smoke agree | Select a source and benchmark |
| Experimental | The application can run, but a platform or timing condition is not qualified | Use for investigation, not a cross-device claim |

Start with the first failing command. Do not delete caches, weaken validation, switch sources, or
rerun every stage before understanding that failure.

| Symptom | First check |
|---|---|
| Controller doctor fails | Supported Python, Git, OpenSSH, submodule/LFS state, and catalog |
| Device is unreachable | `ssh -G <target>` and a manual BatchMode SSH connection |
| V4L2 is unavailable | `v4l2-ctl`, capture-capable `/dev/videoN` nodes, and an exact enumerated mode |
| HSB is unavailable | Dedicated interface, bridge announcement, route, and PTP services |
| Build fails | First target build error, free storage, image provenance, and network approval |
| AI chart is empty | Requested DA3 model, matching engine identity, activation, and admission drops |
| Result is experimental | Clock state, source semantics, graphics evidence, and requested/effective mismatch |

### Choose Python

Use Python 3.11–3.14. On Windows, replace `<python>` below with the first installed selector among
`py -3.14`, `py -3.13`, `py -3.12`, or `py -3.11`. On macOS/Linux, use a `python3` in that range.

### Prepare the controller

```text
git status --short --branch
git submodule status --recursive
<python> -m labctl --json doctor controller
<python> -m labctl dashboard
```

The dashboard prints a loopback URL. Keep that terminal open and stop it with Ctrl-C. If doctor
reports missing submodule or Git LFS content, review local changes and obtain network approval
before running `git submodule update --init --recursive` or `git -C external/hololink lfs pull`.

### Inspect and onboard a target

```text
<python> -m labctl --json doctor target <ssh-target>
<python> -m labctl --json onboard <ssh-target> --name "<display-name>" --source <source>
<python> -m labctl --json onboard <ssh-target> --name "<display-name>" --source <source> --apply --approve-sudo
```

Use `hsb`, `v4l2`, `synthetic`, or `auto`. The first `onboard` is a preview. Add `--allow-network`
only when the preview reports missing locked inputs and the device owner approves downloads.

### Probe a V4L2 camera

```text
<python> -m labctl --json probe <host> --source v4l2 --video-device /dev/video0 --video-format MJPG --video-width 1920 --video-height 1080 --video-fps 30
<python> -m labctl --json probe <host> --source v4l2 --video-device /dev/video0 --video-format MJPG --video-width 1920 --video-height 1080 --video-fps 30 --record --apply
```

Choose the device and mode from the first probe response. Do not assume `/dev/video0` or infer a
slower discrete rate from a faster one.

### Run and export a benchmark

Start the dashboard first. Use the matching configuration files under `configs/benchmark/`.

```text
<python> -m labctl benchmark graphics <host> --disable
<python> -m labctl benchmark graphics <host> --disable --apply
<python> -m labctl --json benchmark register <host> --config-file configs/benchmark/physical-v4l2-single.json --label v4l2-single --repeats 3 --samples 2000 --graphics-state disabled --apply
<python> -m labctl --json benchmark register <host> --config-file configs/benchmark/physical-v4l2-distributed.json --label v4l2-distributed --repeats 3 --samples 2000 --graphics-state disabled --apply
<python> -m labctl benchmark run --host <host> --apply
<python> -m labctl --json benchmark wait --host <host> --timeout 3600 --poll 2
<python> -m labctl benchmark validate-source <host> --source v4l2 --experiment-id <single-id> --experiment-id <distributed-id> --apply
<python> -m labctl benchmark export --host <host> --output results.zip
<python> scripts/bundle_tail_report.py results.zip
```

Restore the graphics state observed before the run. A completed queue is not automatically a
qualified result: verify every row and the source-validation response.

### Inspect a custom application manually

```text
<python> .agents/skills/determinism-lab-instrument-app/scripts/inventory.py --workspace "<workspace>" --root "<application-relative-path>"
<python> .agents/skills/determinism-lab-instrument-app/scripts/validate_plan.py --workspace "<workspace>" "<plan-path>"
<python> scripts/run_instrumented_app.py prepare --workspace "<workspace>" --plan "<plan-path>" --output "<new-config-path>"
```

Owner confirmation of the proposed endpoints is required before source edits. Use
`<python> -m labctl custom-app run --help` for the typed target execution interface.

### Run repository tests

```text
<python> tools/run_tests.py --group all
```

For advanced options, use `<python> -m labctl --help` and the relevant subcommand `--help`. Agent
procedure and safety boundaries live in [AGENTS.md](AGENTS.md) and the repository skills.
