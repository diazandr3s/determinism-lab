# Instrumentation plan contract

Load this reference after inventorying an application and before authoring or validating a plan.
The plan is a review artifact. A valid file proves only closed-schema shape, current source-byte
identity, unique anchors, and the phase-1 safety boundary. It does not prove endpoint meaning,
authorize a patch, qualify overhead, or make a metric comparison-grade.

## Commands

From the repository root, substitute a supported Python 3.11–3.14 interpreter for `<python>`:

```text
<python> .agents/skills/determinism-lab-instrument-app/scripts/inventory.py --workspace . --root <application-relative-path>
<python> .agents/skills/determinism-lab-instrument-app/scripts/validate_plan.py --workspace . <plan-relative-path>
<python> scripts/run_instrumented_app.py prepare --workspace . --plan <plan-relative-path> --output <new-run-config-path>
```

Inventory and validation are local and read-only. Inventory emits sorted JSON with no timestamps
or absolute paths. Validation exits nonzero when source bytes have changed since the plan was
written. `prepare` is the last pre-patch gate: it validates again, exclusively creates one
digest-bound run configuration, refuses to overwrite an existing path, and prints the exact
`config_sha256` required by every later dry-run/apply.

Run `prepare` after owner confirmation and immediately before applying the instrumentation patch.
Retain the approved plan, run configuration, and printed digest. The plan's source hashes are
intentionally stale after the patch; do not rewrite them or prepare a replacement from post-patch
source.

## No-overwrite, digest-bound run configuration

The prepared `determinism-lab/host-span-run-config/v1` file binds the application ID, approved plan
SHA-256, named recorder producer, runtime/build A/B control, and ordered span IDs, wire IDs, and
labels. File creation is no-overwrite, not an immutable-filesystem guarantee. The controller and
finite runner reject bytes that do not match the printed digest and retain that identity in the
adjacent run manifest. This bridge validates the owner's pre-patch decision without pretending the
instrumented bytes were the original reviewed bytes.

## Inventory boundary

Defaults are 2,000 files, 64 MiB total bytes, 4 MiB per file, and 5,000 textual signals. Explicit
limits may not exceed 20,000 files, 512 MiB total, 32 MiB per file, or 50,000 signals. Within a Git
workspace, the scanner asks Git for the union of tracked files and non-ignored untracked files
under the requested root. Standard `.gitignore`, repository excludes, and global excludes
therefore omit normal ignored `.venv`, `venv`, generated, and build-output trees without an
inventory-specific exclusion list; tracked files remain selected. Do not edit ignore rules merely
to make an inventory pass.

For a non-Git workspace, the scanner safely falls back to a bounded walk that skips only `.git`,
`__pycache__`, `build`, and `node_modules`; initialize a reviewed Git workspace when broader
generated trees make that fallback impractical. Both modes reject every selected symlink,
non-regular file, NUL-containing file, non-UTF-8 file, workspace escape, invalid/non-UTF-8 path,
and exceeded file/path/Git-output/content/signal bound. If Git metadata exists but Git cannot
inspect it, inventory fails instead of silently walking a different file set.

CUDA, async, distributed, and mixed-clock signals are review prompts, not execution proofs. Read
the relevant code around every signal before proposing semantics. Absence of a signal is not proof
that an application is synchronous or single-process.

## Closed v1 schema

Every object has exactly the fields shown; unknown and missing fields fail. JSON duplicate keys,
symlinked plans, plans outside the workspace, and plans above 256 KiB fail.

```json
{
  "schema": "determinism-lab/application-instrumentation-plan/v1",
  "application": {
    "id": "stable-id",
    "root": "path/relative/to/workspace",
    "language": "cpp",
    "topology": "single-process",
    "build": {"system": "cmake", "target": "stable_target"}
  },
  "measurement": {
    "record_contract": "determinism-lab/host-span/v1",
    "clock": "host-monotonic",
    "process_scope": "single-process",
    "host_scope": "single-host",
    "producer_model": "single-thread",
    "producer_count": 1,
    "producer_owner": "namespace::RecorderOp::compute scheduler thread",
    "async_handoffs": "keyed-same-process",
    "cuda_timing": "none",
    "cardinality": "exactly-once-per-span-per-sample",
    "outcome_policy": "valid-invalid-or-dropped-per-sample",
    "instrumentation_control": "runtime-toggle",
    "qualification_ceiling": "experimental-until-overhead-qualified"
  },
  "spans": [
    {
      "id": "stable-span-id",
      "wire_id": 1001,
      "label": "Human-readable host path",
      "clock": "host-monotonic",
      "start": {
        "path": "source.cpp",
        "symbol": "namespace::StartOp::compute",
        "event": "Exact event represented by the timestamp",
        "anchor": "one exact, unique source line",
        "source_sha256": "64-lowercase-hex-of-raw-source-bytes"
      },
      "end": {
        "path": "sink.cpp",
        "symbol": "namespace::EndOp::compute",
        "event": "Exact host completion event represented by the timestamp",
        "anchor": "another exact, unique source line",
        "source_sha256": "64-lowercase-hex-of-raw-source-bytes"
      },
      "correlation": "sample-id",
      "completion_semantics": "host-event"
    }
  ]
}
```

Allowed alternatives are `python` language, `python` build system, `none` async handoffs,
`none` correlation for endpoints in the same path and symbol, and
`host-visible-after-explicit-sync` completion. `instrumentation_control` may instead be
`build-toggle`; either form must support an uninstrumented A/B control. `producer_owner` names the
one reviewed thread/symbol that writes records, and every planned sample/span must produce a
valid, invalid, or dropped outcome. A synchronized endpoint describes the host path including its
wait; it is never CUDA kernel timing. There may be 1–64 spans. IDs are 1–80 stable
ASCII identifier characters, wire IDs are unique positive uint32 values within the plan, and each
anchor is at most 240 characters and must occur exactly once in the named UTF-8 source file. Before
catalog integration, allocate metric IDs and wire IDs that are also globally unique in the active
catalog.

The example at `labctl/tests/fixtures/instrumentation_plan_valid.json` is continuously validated
against its source fixture.

## Unsupported phase-1 plans

Stop before patching and route to an advanced instrumentation design when any requested span has:

- CUDA event, stream, enqueue-to-completion, or kernel timing;
- an asynchronous handoff without a stable sample ID;
- a process or host boundary;
- wall/source/device clocks or any mixed-clock subtraction; or
- more than one recorder producer thread.

Do not weaken a field to make validation pass. A separate versioned contract, correlation model,
clock proof, bounded writer design, and targeted tests are required to extend this boundary.
