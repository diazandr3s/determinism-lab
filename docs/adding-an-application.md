# Adding an application

Application descriptors are the shared inventory, but they are not executable plug-ins. The
current code has two explicit runner adapters and application-specific native parsers, so adding a
third application requires reviewed code at the following seams.

1. Add an `applications` descriptor with a stable ID, topology, binary/roles, runner adapter,
   required capabilities, supported source/workload/metric IDs, and smoke scenarios.
   Multiple applications may share a topology when callers send explicit `application_id`; the
   legacy `distributed` selector intentionally fails as ambiguous if more than one distributed
   application exists. The shared request validator enforces the selected descriptor's source and
   active-workload subsets, and benchmark qualification marks undeclared metrics unavailable.
2. Add the native target and its CMake wiring. Reuse the shared wire and sidecar writer, but add
   strict parsing for the new binary or role set; the existing single-process and distributed
   parsers are separate implementations.
3. Register an `ApplicationAdapter` in `dashboard/server/control.py`. Add a new runner adapter only
   when its lifecycle cannot use one of the two currently supported systemd/container contracts.
4. Extend `scripts/run_app.sh` and target units so start, stop, exit status, logs, metrics paths,
   immutable identities, and all roles are explicit.
5. Write the validated effective-configuration/provenance sidecar before execution. Do not call it
   activation evidence: critical and requested AI records prove execution, while viewer activation
   currently has no durable native signal.
6. Update browser behavior only where the catalog-driven selector and standard controls cannot
   represent the application. Any application-ID conditional must have a focused contract test.
7. Add catalog, parser, build, control, collector, benchmark/export, and browser tests. Add fixed-N
   synthetic load smoke for every topology/role contract and a real target release gate.
8. Update the support matrix only after qualified hardware evidence exists.

Acceptance is deliberately more than “add one descriptor”: the new application is selectable,
launchable, fail-closed on unsupported options, produces valid sidecar plus record evidence, passes
its declared smoke scenarios, and exports a checksum-valid result bundle. A future generic plug-in
registry could reduce these touchpoints, but the repository does not claim that abstraction today.
