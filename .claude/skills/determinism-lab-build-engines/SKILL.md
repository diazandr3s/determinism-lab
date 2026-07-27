---
name: determinism-lab-build-engines
description: Build the Depth Anything TensorRT engines that the Determinism Lab uses as its AI workload, correctly for a specific GPU architecture. Use when a machine has no engine, when the AI workload refuses to start or the AI chart stays empty, on errors like "Invalid file path ... .engine", "engine plan file is generated on an incompatible device", "expecting compute X got compute Y", or setInputShape "engineDims.nbDims == dims.nbDims", when choosing between DA3-SMALL and DA3-BASE, when the AI branch is over budget on an integrated GPU, or when someone asks why an engine copied from another machine does not work.
---

# Building the AI-workload engines

The Determinism Lab's antagonist is Depth Anything, run as a TensorRT engine. Its job is to
saturate the same GPU as the critical path so the contention is real. Which model and which
engine you build decides whether that contention is representative — and whether numbers from
different machines can be compared at all.

## Two rules that cause most of the pain

**Engines are architecture-specific.** An engine built for one GPU will not load on a different
one. Copying `models/*.engine` between machines does not work and fails at load with
`engine plan file is generated on an incompatible device, expecting compute 11.0 got compute 12.0`.
Build on (or explicitly for) the target machine.

**Every machine should run the same model.** The AI number is only comparable across platforms if
the same network is doing the work. Running a 25M model on one host and a 120M model on another
makes the AI column meaningless, and it is an easy mistake because both "work".

## Which model

Only two are usable in a field demo:

| Model | Params | Licence | Use for |
|---|---|---|---|
| **DA3-SMALL** | 80M | Apache-2.0 | Integrated GPUs, when you want contended-but-in-budget |
| **DA3-BASE** | 120M | Apache-2.0 | Discrete GPUs; the default antagonist |
| DA3-LARGE / GIANT | — | **CC-BY-NC** | Do not ship — non-commercial |

**Build both on every machine.** DA3 exports a genuinely dynamic-shape graph, so one engine per
model per machine covers every input resolution — and with both models present, the dashboard's
model dropdown and resolution dial both work without rebuilding anything. Two engines per host
is the intended steady state, not a luxury.

Name them `da3_<MODEL>_<arch>.engine`; the dashboard looks them up per host and per model, so a
consistent name is what makes switching a restart rather than an edit.

Choosing between them is a judgement about what you want to show:

- On a **discrete** GPU, BASE at the default resolution sits comfortably inside the frame budget
  and leaves headroom — good for "the critical path holds while the GPU is loaded".
- On an **integrated** GPU, BASE is typically over budget at mid resolutions. That is a
  legitimate demo state (it shows the soft-real-time branch missing its deadline while the hard
  real-time path holds), but if you want *contended and still in budget*, use SMALL.

Do not quietly switch models per machine to make numbers look better. If a platform needs SMALL,
say so and compare SMALL-to-SMALL — that is exactly why both are installed everywhere rather
than picking one per host at build time.

## Build

Run **inside the container, on the target machine**:

```bash
ssh <host> 'docker run --rm --gpus all --runtime=nvidia -e CUDA_VISIBLE_DEVICES=0 \
  -v $HOME/determinism-lab:/work hololink-demo:2.7.0 \
  bash /work/scripts/build_engine_da3.sh --gpu-target <arch> --models DA3-SMALL,DA3-BASE'
```

`--gpu-target` is a label that ends up in the filename (`da3_<MODEL>_<arch>.engine`) — use
something that identifies the architecture, not the hostname, so it is obvious later which GPU
an engine belongs to.

### `CUDA_VISIBLE_DEVICES` is load-bearing on multi-GPU machines

On a platform with both an integrated and a discrete GPU, CUDA enumerates **one device per
process**, and with `CUDA_VISIBLE_DEVICES` unset that device may be the integrated one — not the
GPU you are measuring on. You then get an engine for the wrong architecture that the app refuses
at load, and, worse, benchmark numbers from a GPU you did not intend to test.

Do **not** resolve the ordinal with `nvidia-smi`: nvidia-smi and CUDA index these GPUs
differently. Set it explicitly to the same value the app runs with.

### What the script does, and why it takes a while

1. exports the ONNX from the upstream DA3 exporter (needs network access)
2. runs `graph_surgeon.py` for Holoscan `InferenceOp` compatibility
3. rewrites the graph input to **rank 3 (HWC)** and unsqueezes back to rank 4 inside the graph
4. **verifies the dynamic shapes genuinely generalise** by running the graph at several
   resolutions, and refuses to build an engine for a model that only works at its traced size
5. builds with `trtexec --fp16`
6. benchmarks across the profile and reports each resolution as a % of the 16.7 ms frame budget

Step 4 matters: an ONNX export can *declare* dynamic axes and still be effectively fixed —
that is exactly what happened with the older DA2 exports. Trusting the declaration produces an
engine that fails only at some resolutions.

Step 3 explains a failure you will otherwise find baffling. Holoscan hands `holoinfer` a rank-3
HWC tensor; a rank-4 binding then fails with
`setInputShape: condition: engineDims.nbDims == dims.nbDims`. The static path never calls
`setInputShape`, which is why older static engines tolerate the mismatch and only the dynamic
build hits it.

## Verify

```bash
ssh <host> 'ls -la ~/determinism-lab/models/*.engine'
```

Read the benchmark table the script prints — it is the most useful output. Record it.

**It is a floor, not a forecast.** Those numbers are the engine alone. The AI branch the lab
measures also does its own demosaic, format conversion and resize before the inference, and on
an integrated GPU that preprocessing costs about as much again. Measured on one Thor iGPU with
SMALL: the engine table said 6.6 ms at 504², the in-pipeline AI span was 14.7 ms; at 714² the
table said 11 ms and the pipeline tipped over budget entirely and began queueing.

So use the table to choose a starting resolution, then read the AI row for the truth. A machine
can look comfortable in the engine benchmark and be over budget in the pipeline.

Then point the machine at its engine (dashboard `HOST_ENGINE`, or `ENGINE=` for a direct
launch) and confirm the AI chart fills. If it starts and the chart stays empty, go to
`determinism-lab-troubleshoot`.

## Static engines

If a machine can only run a fixed-shape engine (an older DA2 export, say), the app must be told:
pass `--static-engine`, and pin the input resolution to the size the engine was built at. Getting
this backwards fails at the **first inference**, not at load, which makes it look like a runtime
fault rather than a configuration one:

- dynamic engine treated as static → `Input tensor has rank: 3, Model expects the rank to be 4`
- static engine treated as dynamic → `setInputShape ... engineDims.nbDims == dims.nbDims`

The two failure modes are opposite, so there is no safe default — the setting has to match the
engine that is actually installed. Prefer building a dynamic DA3 engine and removing the special
case entirely.

## When there is no engine

The app treats the antagonist as optional: a missing engine disables the AI branch with a loud
message and the critical path keeps measuring. That is deliberate — losing the headline
measurement because an optional load could not start would be worse. But it means an empty AI
chart can simply mean "no engine here", so check the launch log before assuming a bug.
