---
name: determinism-lab-build-engines
description: Build and verify the approved Depth Anything V3 TensorRT workload engines on the target GPU architecture.
---

# Build target-specific AI engines

Interpreter convention: substitute `py -3` on Windows or `python3` on macOS/Linux for every
`<python>` placeholder below. Run `<python> --version` first and require Python 3.11 or newer. A
bare `python` is acceptable only when that exact executable passes the same version check.

DA3 TensorRT engines are architecture-specific. Do not copy them between platforms and do not
substitute non-commercial DA3 variants.

1. Determine the reviewed architecture label: `dgpu` for the qualified T7000 profile, `igpu` for
   T5000, and `gb10` for DGX Spark. Unknown devices require an explicit label.
2. Preview, then apply with controlled network access:

   ```text
   <python> -m labctl build-engines <host> --gpu-target <arch>
   <python> -m labctl build-engines <host> --gpu-target <arch> --apply --allow-network
   ```

The command builds only `DA3-SMALL` and `DA3-BASE`, verifies dynamic input shapes, and skips valid
existing engines unless `--force` is explicit. Reuse requires the approved 294/714/1400 profile,
pinned model/exporter/graph-surgeon/constraints inputs, immutable build-image ID,
`CUDA_VISIBLE_DEVICES=0`, and the actual engine digest. Engine downloads/builds run on the measured
target, never the controller. A rebuild updates registered engine identities and marks prior smoke
evidence stale.

Afterward run `<python> -m labctl smoke <host> --load --apply`. A custom `ENGINE` override in the
target launcher also requires an exact `AI_MODEL=DA3-SMALL|DA3-BASE`; filenames are not accepted as
model identity. An empty AI metric is a failure when load was requested, not permission to silently
disable load.
