# Adding an input source

Source descriptors document identity and UI capabilities; they do not currently register native
or controller behavior automatically. A source extension must update every executable boundary
below without allowing the implementations to disagree.

1. Add a source descriptor with a stable ID, native factory ID, probe adapter, display priority,
   transports, settings schema, and required capabilities.
2. Implement `CaptureSource` and register it in the central C++ capture factory. Report effective
   source/transport, geometry, FPS, tensor contract, and timestamp availability. Keep sensor graph
   construction out of each application's `compose()`.
3. Add strict source/transport parsing to both native CLI implementations. These parsers are
   currently separate and require parity tests.
4. Extend the shared closed schema in `labctl/request_schema.py`, then the
   `scripts/run_app.sh`/`dashboard/server/control.py` environment mapping. Both `labctl` preview
   and dashboard apply must use that same validator. Update the source selector in
   `dashboard/web/js/source.js`; its option value must be
   the runtime request value, not its display label or catalog ID. Add browser controls only for
   settings the descriptor schema cannot render safely.
5. Extend `labctl probe` with a read-only probe and explicit selection behavior. `--source auto`
   uses the implemented HSB, then format-enumerated V4L2, then synthetic order; a named source must
   fail closed rather than fall through. Distinguish `detected`, `not_detected`,
   `probe_unavailable`, `probe_failed`, ambiguity, and invalid responses. A NIC, device filename,
   or character node alone is not detection. Preserve readiness independently for unchanged
   sources.
6. Define the clock domain, timestamp validity and ordering, fallback behavior, metric-level
   qualification, and effective-manifest fields. Missing timestamps must make the affected metric
   unavailable or invalid, never zero. Frame gaps, deadline misses, invalid/short capture state,
   and AI admission/drop accounting remain fixed benchmark integrity/quality fields rather than
   source-declared metric plug-ins.
7. Add catalog, both-parser, factory, capability-absent build, launcher, controller-probe,
   collector, and browser tests. In particular, extend `dashboard/tests/test_catalog_contract.py`,
   `test_bridge_probe.py`, `test_ingest_settings.py`, `test_persistence.py`,
   `test_sim_host_config.py`, and `test_experiments_ui.js`, plus the source-probe cases in
   `labctl/tests/test_labctl.py`. Run both-topology fixed-N synthetic-equivalent smoke and add a
   physical hardware release gate before claiming qualification.

The current source selector is an executable mapping, not just presentation text:

| Meaning | HSB | USB camera | Synthetic |
|---|---|---|---|
| Catalog descriptor ID | `hsb` | `v4l2` | `synthetic` |
| Selector and run-request value | `roce` | `v4l2` | `sim` |
| Effective-manifest source | `hsb` | `v4l2` | `sim` |
| Observed receiver vocabulary | `roce`, `linux`, or `coe` | `usb` | `sim` |

Add a new `SOURCES` option in `dashboard/web/js/source.js`, teach `setSource()`/the host API to
persist that request value, and capture the same value in every registered experiment. Do not feed
an observed receiver name such as `usb` back into the selector or launcher. The persistence and
ingest-setting tests above deliberately keep these vocabularies separate because most values
overlap and a mix-up can silently measure a different front-end than the result label claims.

Synthetic remains the final always-available automatic fallback and must never masquerade as
physical sensor latency. An explicitly requested source never falls back. If automatic selection
becomes descriptor-driven, remove the explicit ordering code and add a single parity test rather
than leaving two authorities in place.
