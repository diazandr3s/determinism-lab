# Determinism Lab extension catalog

`catalog.json` is the reviewed, versioned description of the applications, input sources,
workloads, metrics, and qualified platform families exposed by the lab. Runtime state such as a
host address, cable, engine path, or readiness result never belongs here.

The dashboard publishes this document through `/api/catalog`, and the browser uses the generated
`dashboard/web/js/catalog.generated.js` snapshot so it can start with no network dependency. Run
`python3 tools/catalog_codegen.py --check` in CI; omit `--check` to regenerate after an intentional
catalog change.

Extension rules:

- An application adds an `ApplicationDescriptor` plus a runner adapter. Its implementation may be
  C++, but it must emit the effective-run manifest and pass every declared smoke scenario.
- A source adds a `SourceDescriptor`, a probe adapter, and a `CaptureSource` factory registration.
  Source and transport are separate identifiers.
- A metric adds a stable descriptor and emitter field. Timing-span discovery and aggregation are
  descriptor-driven. Counters still require explicit collector/export/browser support; `gauge`
  is not a supported kind yet. Do not assume a descriptor alone makes a new metric visible.
- A qualified platform owns one reviewed `build_profile` (GPU/image mode, engine target, Hololink
  capability, and CUDA architecture). `labctl` consumes this profile directly; an experimental
  platform deliberately has no inferred build defaults.

Catalog IDs and numeric metric `wire_id` values are append-only once released.

`dependency-lock.json` pins every source repository and model revision used to build TensorRT
engines. Python resolution is locked by `scripts/engine-python-constraints.txt`; each engine build
also writes its resolver report and `pip freeze` output next to the generated artifacts.
