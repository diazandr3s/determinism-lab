# Adding a metric

This extension path is for timing spans. Frame gaps, deadline misses, invalid/short capture state,
and AI admission/drop accounting are fixed benchmark integrity/quality fields, not descriptor-driven
metrics. Changing one of those fields requires an explicit versioned collector, qualification,
export/schema, and browser change; adding a counter descriptor alone is not supported.

1. Add a `span` metric descriptor with stable ID/wire ID, unit, clock domain, validity rule,
   aggregation set, optional deadline/diagnostic role, UI group, and any default, source-,
   transport-, or topology-specific qualification. A policy is required whenever an adapter
   changes either endpoint of a nominally shared span.
2. Add the emitter value and presence state. Missing is not zero; invalid timestamps/frame identity
   must be counted and excluded before arithmetic.
3. Extend the versioned C++ wire declaration and Python decoder together, then update the wire
   agreement check. The catalog describes a metric; it does not generate either binary layout.
   The current runtime has a raw fixed-record file ABI, not a datagram header. Require the adjacent
   sidecar's exact wire version before decoding; when a layout changes, either add an explicit
   versioned decoder/migration or reject the prior version loudly rather than assuming the latest
   schema can read it.
4. Timing spans use descriptor-driven discovery and aggregation. `counter` and `gauge` are not
   supported catalog extension kinds. Do not overload a span descriptor for a quality field or add
   a bespoke branch without versioning the fixed benchmark integrity contract.
5. Add C++/Python round trips, malformed/presence tests, aggregation fixtures, catalog validation,
   UI rendering, CSV/JSON, and bundle schema coverage.

A timing metric must state whether its endpoints share a clock and whether both timestamp events
have established semantics. PTP can bound clock alignment; it cannot by itself prove that a
receiver timestamp represents the event named by an end-to-end latency claim.
