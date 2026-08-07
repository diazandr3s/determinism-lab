# Host-span Holoscan Python example

This finite two-operator graph is the known-good qualification fixture for the observe-only
custom-app adapter. It is not a reference latency benchmark. Its one experimental span begins
immediately before the source emits a sample token and ends after deterministic host work in the
sink. `run-in-container.sh` pins the deployed Holoscan image by immutable image ID at execution.

Use the repository-level custom-app workflow and the checked-in `instrumentation-plan.json`.
The target workspace must be a user-owned Git checkout; never run this directory directly from an
unversioned copy. See `docs/adding-an-application.md` for the prepare, preview, apply, dashboard,
and evidence-review sequence.
