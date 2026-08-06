# Dashboard tests

Headless checks for the parts of the dashboard that are easy to break and expensive to notice.
**No device is touched** — every input is fabricated JSON in the same shape the dashboard backend
sends,
so these are safe to run from anywhere, including while the bench is measuring.

Use Python 3.11–3.14. On Windows select `py -3.14`, `py -3.13`, `py -3.12`, or `py -3.11`
explicitly rather than `py -3`; on macOS/Linux use a `python3` whose version is `>=3.11,<3.15`:

```text
<python> tools/run_tests.py --group dashboard
```

The runner invokes each legacy script in a fresh process (some intentionally patch module-level
state), then runs the browser contract with Node. It is the supported command on Windows, macOS,
and Linux. Native and catalog/controller contracts are separate release groups documented in the
repository README.

`test_sim_host_config.py` redirects the registry to a temp file before anything reads it, so it
cannot touch the real lab even by accident.

No Python or npm packages are required: the checks use Python's stdlib and Node's `vm` with a
small DOM stub. Node 22 is a release-test prerequisite; it is not required to run the dashboard
and this contract is not real-browser end-to-end or visual-layout coverage.

Each check exists because something was actually wrong:

| File | Caught |
|---|---|
| `test_experiments_ui.js` | a label prefix that stacked device names after a rename; a `n/a` span rendering as if it had been measured |
| `test_bench_driver.py` | the cold priming start being done once per run rather than once per host, which would have left every machine after the first with an incomparable first row |
| `test_bench_terminal_states.py` | a Stop pressed during the final priming/restart wait being overwritten by `done`; and rejected final device stops being ignored after otherwise valid rows were captured |
| `test_benchmark_routes.py` | whole-lab actions 400-ing because they were checked after the per-host lookup |
| `test_physical_source_validation.py` | readiness being promoted from labels or summaries without raw recomputation; incomplete topology/repeat coverage; mixed graphics state; stale deployment identity; and missing/tampered immutable evidence |
| `test_graphics_attestation.py` | stale, unknown, skipped, or changed GDM observations being presented as a verified benchmark comparison axis |
| `test_bridge_probe.py` | a *static* `rx_Delay_Req` total reading as a healthy PTP link — the exact shape of a counter left over from before a re-cable; and a capture mode the camera cannot actually do at the configured rate |
| `test_ingest_settings.py` | an experiment replaying against whatever the host is set to *today* rather than what it captured. `source` was read from the registry at launch time, so a point registered as synthetic and then re-cabled measured the sensor bridge while its label, its config column and its exported row all said synthetic — silently wrong, which is the worst kind |
| `test_persistence.py` | settings the UI could change but never saved: the webcam's capture mode had a registry field nothing ever wrote to, and the bridge's transport had no field at all and reset to `auto` on every page load. Also pins that the *configured* source vocabulary (`roce`/`v4l2`/`sim`) is not the *observed* receiver one (`roce`/`usb`/`sim`/`linux`) — they overlap on two values out of four, which is exactly enough for a mix-up to look correct on the bench you happen to test |
| `test_sim_geometry.py` | the `--sim-bytes` rounding rule, which exists in C++ *and* Python — the same duplication that broke the wire format five separate times |
| `test_no_duplicate_defs.py` | a scripted edit that duplicated a whole panel block — JS keeps the LAST declaration, so the stale copy was live while every test passed; plus two CSS rules whose later copy silently killed the earlier |
| `test_sim_host_config.py` | a front-end string reaching `run_app.sh` unvalidated, which falls through to the sensor-bridge branch on a machine with no bridge |
| `test_backend_reliability.py` | strict wire/sidecar validation, fixed-N AI capture, provenance qualification and bundles, registry locking and identity, cross-platform pipe/SSE behavior, POST protection, and host lifecycle edge cases |
| `test_catalog_contract.py` | unresolved descriptor references, stale generated browser data, platform/runtime drift, mutable dependency revisions, and network-dependent browser assets |

The UI test reads the `<script src>` tags out of `web/index.html` and loads those files into a `vm` context IN TAG ORDER — the front-end is split by line range, so order is load-bearing. That means it also fails on a
plain syntax error or an undefined top-level reference anywhere in the page — which is worth more
than the assertions on some days, because the page has no build step and a typo is otherwise found
by opening the browser.

## What these cannot see

They run the page's scripts in a `vm` with a stub DOM, so **nothing is ever laid out**. A purely
presentational failure passes every check while the page is unusable — that has happened twice
here (a modal scrim that was never hidden, and a flex child that pushed a button out of its
panel). `test_hidden_overrides.py` and `test_no_duplicate_defs.py` catch two narrow textual
versions of that class; the general case needs a headless browser, which would add a runtime test
dependency to a project whose controller range is Python 3.11–3.14, OpenSSH, and a browser. That trade
has not been made, deliberately — but it is why CSS here is still verified by eye.
