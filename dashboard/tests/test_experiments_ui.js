// Headless smoke test for renderExperiments(): loads the dashboard's page script into a vm with a
// minimal DOM stub and asserts what the Experiments table produces for empty / queued / measured
// snapshots. No device is touched -- the input is fabricated JSON in the same shape as /stream.
const fs = require("fs"), vm = require("vm"), assert = require("assert");

const path = require("path");
const WEB = path.dirname(process.argv[2] || path.join(__dirname, "..", "web", "index.html"));
const html = fs.readFileSync(
  process.argv[2] || path.join(__dirname, "..", "web", "index.html"), "utf8");
const catalog = JSON.parse(fs.readFileSync(path.join(__dirname, "..", "..", "catalog",
                                                     "catalog.json"), "utf8"));
const css = fs.readFileSync(path.join(WEB, "css", "dashboard.css"), "utf8");
// The page's scripts, IN TAG ORDER. index.html no longer inlines them, and the order is load-
// bearing: the files were split by line range out of one script, so top-level execution order is
// what it always was. Concatenating them here reproduces exactly what the browser runs.
// Vendor libraries are represented by the tiny stubs below; execute only first-party scripts.
// This keeps the test about our integration rather than reimplementing a browser for uPlot.
const src = [...html.matchAll(/<script src="((?!http)[^"]+)"><\/script>/g)]
  .map(m => m[1]).filter(name => !name.startsWith("vendor/"))
  .map(name => fs.readFileSync(path.join(WEB, name), "utf8")).join("\n");

const els = {};
function mkClassList() {
  const names = new Set();
  return {
    add(...items) { items.forEach(item => names.add(item)); },
    remove(...items) { items.forEach(item => names.delete(item)); },
    contains(item) { return names.has(item); },
    toggle(item, force) {
      const enabled = force === undefined ? !names.has(item) : !!force;
      if (enabled) names.add(item); else names.delete(item);
      return enabled;
    },
  };
}
function mkEl(id) {
  return els[id] = {id, dataset: {}, innerHTML: "", style: {}, classList: mkClassList(),
                    children: [], appendChild(c) { this.children.push(c); }, textContent: "",
                    addEventListener(){}, setAttribute(){}, removeAttribute(){}, querySelectorAll: () => [],
                    getContext: () => ({}), value: "", checked: false, hidden: false};
}
const document = {
  // Auto-vivify: the page wires up listeners on many ids at load. We only assert on
  // #experiments-body, so every other id can be a throwaway stub.
  getElementById: id => els[id] || mkEl(id),
  createElement: () => mkEl("_" + Math.random()),
  querySelectorAll: () => [], querySelector: () => null,
  addEventListener(){}, body: mkEl("body"), documentElement: mkEl("html"),
};
mkEl("experiments-body");

let _timerId = 0;
const ctx = {
  document, window: {addEventListener(){}, location: {hash: ""}, matchMedia: () => ({matches: false})},
  console, JSON, Math, Date, Object, Array, String, Number, isNaN, parseInt, parseFloat,
  setTimeout: () => 0, setInterval: () => ++_timerId, clearTimeout(){}, clearInterval(){},
  requestAnimationFrame: () => 0,
  fetch: () => Promise.resolve({ok: true, status: 200, json: () => Promise.resolve({})}),
  EventSource: function () { this.addEventListener = () => {}; this.onmessage = null; },
  localStorage: {getItem: () => null, setItem(){}, removeItem(){}},
  confirm: () => true, alert(){}, devicePixelRatio: 1,
  location: {hash: "", href: "http://localhost/"}, history: {replaceState(){}, pushState(){}},
  navigator: {userAgent: "node"}, ResizeObserver: function () { this.observe = () => {}; },
  uPlot: function () { return {setData(){}, setSize(){}, scales: {}}; },
  DETERMINISM_CATALOG: catalog,
};
ctx.globalThis = ctx;
vm.createContext(ctx);
vm.runInContext(src, ctx, {filename: "index.html"});

const body = els["experiments-body"];
const R = ctx.renderExperiments;
assert(typeof R === "function", "renderExperiments not defined");
const measureLabels = vm.runInContext(`BENCHMARK_MEASURES.map(metric => metric.label)`, ctx);
assert.deepStrictEqual(Array.from(measureLabels), ["Source to Memory", "Critical Path",
                                                   "Frame Prep", "AI Path"]);
assert(ctx.readinessView({readiness: {status: "ready"}}).label === "operationally ready",
       "setup readiness must not imply scientific qualification");
const exercised = ctx.readinessView({readiness: {
  status: "ready", selected_source: "hsb",
  source_evidence: {hsb: {validation: {status: "ready"}}},
}});
assert(/HSB exercised/.test(exercised.label) && /remains experimental/.test(exercised.detail),
       "physical path readiness must remain explicit about HSB metric qualification");

// --- 1. nothing registered anywhere -----------------------------------------------------------
R({1: {bench: {queue: [], results: [], run: null}}});
assert(/Registered Experiments/.test(body.innerHTML), "the registered section is always present");
assert(/No experiments registered yet/.test(body.innerHTML), "empty registered state missing");
assert(/Nothing registered yet/.test(body.innerHTML), "empty results state missing");
assert(!/<table/.test(body.innerHTML), "neither empty state should draw a table");
console.log("ok  both empty states");

// --- 1b. registered but not measured: the RESULTS table exists anyway ---------------------------
// It used to appear only once a number arrived, so during the minutes you most want to know
// whether anything is happening there was nothing to look at. A row per outstanding repeat, all
// cells n/a, also shows the SHAPE of the run before it starts.
R({1: {bench: {queue: [{id: 5, label: "", seq: 1, repeats: 3, samples: 2000,
                        config: {kernel: "roi"}}], results: [], run: null}}});
const h0 = body.innerHTML;
// TWO tables on the page: the registered one (class="res regtable") and the results one
// (class="res"). Counting them is sturdier than splitting on the word "Results", which also
// appears in button labels and tooltips.
assert((h0.match(/<table class="res/g) || []).length === 2,
       "both tables must be drawn once a point is registered: " + h0.slice(-500));
assert((h0.match(/class="na">n\/a/g) || []).length >= 12,
       "3 repeats x 4 primary span columns of n/a: " + h0.slice(-600));
assert(/>1\/3</.test(h0) && />2\/3</.test(h0) && />3\/3</.test(h0),
       "one row per outstanding repeat: " + h0.slice(-600));
assert(/data-exp="1:5"/.test(h0), "result rows carry the link key for the hover highlight");
assert(/Clear All<\/button>/.test(h0), "registered experiments need one whole-table clear action");
assert(/Download bundle ZIP<\/button>/.test(h0) &&
       /class="rtab" disabled[\s\S]*exportResults\('bundle'\)/.test(h0),
       "bundle download must be named clearly and disabled before any result exists");
console.log("ok  the results table is drawn from registration, not from the first measurement");

// --- 2. registered but not yet run --------------------------------------------------------------
// The queue is the section ABOVE; the results table stays empty. Showing queued rows in both would
// be the same list twice, once full of dashes.
const q = (id, label, repeats) => ({id, label, repeats, samples: 2000,
                                    config: {kernel: "nbody", bodies: 32768, knobs: "k1,k2"}});
const snap2 = {
  1: {bench: {queue: [q(11, "baseline", 2)], results: [], run: null}},
  2: {bench: {queue: [q(21, "baseline", 1)], results: [], run: null}},
};
R(snap2);
let h = body.innerHTML;
assert(/regtable/.test(h), "the registered table is missing: " + h.slice(0, 300));
assert((h.match(/<input class="txt regedit"/g) || []).length === 2,
       "one editable label per registered point");
assert(/nbody 32k · K1,K2/.test(h) || /nbody 32k/.test(h), "the configuration is summarised");
assert(/>Start All</.test(h) && />Start Selected</.test(h),
       "both Start buttons belong to the registered section");
assert(/queueclear"[^>]*onclick="clearAllExperiments\(\)"/.test(h),
       "Clear All must sit in the registered header and clear the complete queue");
assert(/\.selall[^}]*width:\s*76px/s.test(css),
       "Select All and Unselect All need one fixed button width");
assert(/class="lbl qmeta cfgcol regcfg"/.test(h) &&
       /aria-expanded="false"[^>]*[\s\S]*click to expand/.test(h),
       "registered configurations must start collapsed with an explicit expansion control");
assert(/\.expcard table\.regtable th\.cfgcol,[^}]*width:\s*260px;[^}]*min-width:\s*260px;[^}]*max-width:\s*260px/s
         .test(css) &&
       /\.regcfg\.expanded \.regcfgtext[^}]*white-space:\s*normal/s.test(css) &&
       /\.regtable td\s*\{[^}]*vertical-align:\s*middle/s.test(css),
       "Configuration must keep a fixed width, wrap only when expanded, and stay mid-height aligned");
ctx.toggleRegisteredConfig(1, 11);
R(snap2);
assert(/class="lbl qmeta cfgcol regcfg expanded"/.test(body.innerHTML) &&
       /aria-expanded="true"[^>]*[\s\S]*collapse/.test(body.innerHTML),
       "expanding one registered configuration must reveal its wrapped row-local state");
ctx.toggleRegisteredConfig(1, 11);
R(snap2);
// Start All comes FIRST: it is the common case, and the selected variant is the
// qualified one you reach for after ticking something.
assert(h.indexOf(">Start All<") < h.indexOf(">Start Selected<"),
       "Start All must precede Start Selected");
assert(/Validate Physical Source/.test(h), "the explicit physical validation control is missing");
assert(/2 points · 3 runs/.test(h), "count points AND runs -- repeats are what costs bench time");
assert(/<th[^>]*>Registered<\/th>/.test(h), "a registration timestamp column: " + h.slice(0, 700));
assert(/removeExp\(/.test(h), "delete must go through the confirm, not straight to unregister");
// The label reaches an onclick attribute. JSON.stringify adds real double quotes, so it has to be
// escaped AFTER stringifying -- escaping first leaves them raw, the attribute ends early, and the
// handler is cut off mid-call ("Unexpected end of input"). That shipped once.
R({1: {bench: {queue: [{id: 7, label: 'has "quotes" & <angles>', repeats: 1, samples: 2000,
                        config: {}}], results: [], run: null}}});
const del = body.innerHTML.match(/onclick="removeExp\([^"]*"/);
assert(del, "the remove handler must survive a label with quotes in it");
assert(!/removeExp\([^"]*[^;&]"[a-z]/i.test(body.innerHTML),
       "a raw quote inside the onclick attribute: " + del[0]);
console.log("ok  a label with quotes does not break the remove handler");
console.log("ok  registered points list above");

R({1: {bench: {queue: [Object.assign(q(12, "gdm-axis", 1), {graphics_expected: true})],
                    results: [], run: null}}});
assert(/Graphical Desktop ON/.test(body.innerHTML),
       "registered rows must expose their requested graphical-desktop axis");

// Exactly two selected points on one device enable the preview/apply physical validation action.
vm.runInContext('selectedExps.clear(); selectedExps.add("1:31"); selectedExps.add("1:32")', ctx);
R({1: {bench: {queue: [q(31, "single", 3), q(32, "distributed", 3)],
                    results: [], run: null}}});
assert(/<button class="btn"\s+onclick="benchValidatePhysicalSource\(\)"/.test(body.innerHTML),
       "one-device topology pair must enable physical validation: " + body.innerHTML.slice(0, 900));
vm.runInContext('selectedExps.clear()', ctx);

// A point registered before the timestamp existed shows an em dash rather than an invented time.
R({1: {bench: {queue: [{id: 5, label: "old", repeats: 1, samples: 2000, config: {}}],
               results: [], run: null}}});
assert(/regwhen">—</.test(body.innerHTML), "a missing stamp must read as unknown, not be faked");
R({1: {bench: {queue: [{id: 6, label: "new", repeats: 1, samples: 2000, config: {},
                        registered_at: "2026-07-30 11:22:33"}], results: [], run: null}}});
assert(/2026-07-30 11:22:33/.test(body.innerHTML), "the stamp must be shown as recorded");
console.log("ok  the registration time is shown, and absence is not faked");

// Rows come out in REGISTRATION order across every device, not grouped by device. A matrix is
// built by alternating machines -- T7000/baseline, Mini/baseline, T7000/K1, Mini/K1 -- and
// grouping tears those apart into two columns that no longer say what was done when. The id
// counter is global to the store and strictly increasing, which is why it is the sort key: the
// timestamp has one-second resolution and is missing on older points.
R({
  1: {bench: {queue: [q(1, "zulu", 1), q(4, "alpha", 1)], results: [], run: null}},
  2: {bench: {queue: [q(2, "yankee", 1), q(3, "bravo", 1)], results: [], run: null}},
});
const order = [...body.innerHTML.matchAll(/editExp\((\d+),(\d+),'label'/g)].map(m => +m[2]);
assert.deepStrictEqual(order, [1, 2, 3, 4],
  "registered points must be in registration order across hosts, got " + JSON.stringify(order));
console.log("ok  registered points are chronological across devices, not grouped or alphabetical");

// --- 3. one point measured, one running ---------------------------------------------------------
const res = {
  host_id: 1, experiment_id: 11, label: "baseline", repeat: 1, repeats: 2,
  at: "2026-07-30 09:00:00", samples_target: 2000, short: false, aborted: null,
  clocks: {locked: true}, gaps: 3, deadline_miss_pct: 0.1, budget_ms: 16.67,
  ai_admission_drops: 7, ai_input_attempts: 2007, ai_admission_drop_pct: 0.35,
  ai_acceptance_pct: 99.65, ai_admission_window: "first-accepted-post-snapshot",
  config: {kernel: "roi"},
  graphics_expected: false, graphics_enabled: false,
  graphics_attestation: {
    status: "verified", before_observed_at: 1, capture_started_at: 2,
    capture_ended_at: 3, after_observed_at: 4,
  },
  qualification: "experimental", qualification_reasons: ["fixture comparison warning"],
  metric_qualifications: {
    photon_to_memory: {status: "unavailable", reasons: ["no source timestamp"]},
    sensor_readout: {status: "unavailable", reasons: ["not an HSB source"]},
    critical_host_path: {status: "comparison-grade", reasons: []},
    frame_prep_gpu: {status: "comparison-grade", reasons: []},
    frame_preparation: {status: "comparison-grade", reasons: []},
    critical_compute: {status: "comparison-grade", reasons: []},
    ai_workload: {status: "comparison-grade", reasons: []},
  },
  spans: {host_path: {n: 2000, p50: 1.73, p99: 2.90, mean: 1.91, std: 0.12, max: 10.2},
          frame_prep_gpu: {n: 2000, p50: 0.42, p99: 0.80, mean: 0.55, std: 0.04, max: 2.8},
          compute: {n: 2000, p50: 1.23, p99: 2.34, mean: 1.50, std: 0.11, max: 9.9},
          prep: {n: 2000, p50: 0.5, p99: 0.9, mean: 0.6, std: 0.05, max: 3.0},
          ai: {n: 2000, p50: 12.0, p99: 14.0, mean: 13.0, std: 0.4, max: 20.0}},
};
const snap3 = {
  1: {bench: {queue: [q(11, "baseline", 2)], results: [res],
              run: {active: true, host_id: 1, total: 3, index: 1, point: "baseline",
                    repeat: 2, phase: "capturing", captured: 500, target: 2000, message: ""}}},
  2: {bench: {queue: [q(21, "baseline", 1)], results: [], run: null}},
};
R(snap3);
h = body.innerHTML;
assert(/1\.73/.test(h) && /0\.42/.test(h),
       "primary host-path and CUDA Frame Prep p50 values are not shown by default");
assert(/n\/a/.test(h), "transport should render n/a when the span is absent");
assert(/class="explink rrun"/.test(h),
       "the point being measured must still appear before it finishes");
// ...and its cells say so, in the state between "queued" and a number.
assert(/class="capturing">capturing…/.test(h),
       "a row being captured must show it in every span cell: " + h.slice(-700));
assert(/capturing…/.test(h), "running row should show the phase");
assert(/Stop</.test(h) && !/Start Experiment/.test(h), "Stop replaces Start during a run");
assert(/dropped: 3 frames/.test(h), "provenance tooltip missing");
assert(/AI DROP/.test(h) && /7 AI inputs were intentionally rejected/.test(h),
       "AI admission loss must be a visible row flag with its exact counter delta");
assert(/AI admission: 7 dropped of 2007 inputs/.test(h),
       "AI admission denominator is missing from the result tooltip");
assert(/Source to Memory/.test(h) && /Frame Prep/.test(h) &&
       !/Sensor Readout/.test(h),
       "results must show the four primary metrics and hide technical breakdowns");
assert(/Diagnostic only/.test(h), "plain-language result qualification must be visible");
assert(!/GDM INACTIVE · VERIFIED/.test(h),
       "verified desktop state must remain provenance instead of row status noise");
assert(!/regedit"[^>]*>/.test(h.split("</table>")[0].replace(/disabled/g, "")) ||
       /disabled/.test(h.split("</table>")[0]),
       "editing must be disabled while a run is active");
console.log("ok  a measured row, a live row, and editing locked during a run");

const failedRes = Object.assign({}, res, {
  aborted: "green context activation failed", outcome: "failed", qualification: "invalid",
  qualification_reasons: ["capture aborted before samples arrived"], spans: {},
});
R({1: {bench: {queue: [q(11, "bad split", 1)], results: [failedRes], run: null}}});
h = body.innerHTML;
assert(/>Failed<\//.test(h) && /green context activation failed/.test(h) &&
       /Check the host Logs section/.test(h),
       "an operationally failed point must remain Failed with a Logs invitation: " + h.slice(-900));

const userAbortedRes = Object.assign({}, failedRes, {
  experiment_id: 12, label: "stopped", aborted: "stopped by user", outcome: "aborted",
});
R({1: {bench: {queue: [q(12, "stopped", 1)], results: [userAbortedRes], run: null}}});
h = body.innerHTML;
assert(/>Aborted<\//.test(h) && /Stopped by user; no valid result/.test(h) &&
       !/>Failed<\//.test(h),
       "a user-stopped capture must be Aborted rather than Failed: " + h.slice(-900));
console.log("ok  failures and user-aborted captures have distinct result statuses");

// A registered queue owns the lab's host-operation lease. The browser must mirror that contract
// instead of leaving controls clickable only for the server to reject them.
const lockNotice = mkEl("benchlock-96");
const lockedWork = mkEl("hostwork-96");
ctx.setHostBenchmarkLock(96, true);
assert(lockNotice.hidden === false && lockedWork.inert === true &&
       lockedWork.classList.contains("benchmark-locked"),
       "an active benchmark must visibly lock every host interaction surface");
ctx.setHostBenchmarkLock(96, false);
assert(lockNotice.hidden === true && lockedWork.inert === false &&
       !lockedWork.classList.contains("benchmark-locked"),
       "the host interaction surface must unlock after benchmark cleanup finishes");
assert(/Host controls temporarily locked/.test(src) && /View Experiments/.test(src) &&
       /\.hostwork\.benchmark-locked[^}]*pointer-events:\s*none/s.test(css),
       "the lock needs a clear explanation, escape route, and visual interaction guard");
console.log("ok  registered runs lock host interactions with clear progress guidance");

ctx.setExpStat("mean");
R(snap3);
h = body.innerHTML;
const statButtons = [...h.matchAll(/class="mbtn(?: on)?"[^>]*>([^<]+)<\/button>/g)]
  .map(match => match[1]);
assert.deepStrictEqual(statButtons, ["p50", "p99", "mean", "std", "max", "abs jitter"],
       "result statistic buttons have the wrong order: " + JSON.stringify(statButtons));
assert(/1\.91/.test(h) && /0\.55/.test(h), "mean selector did not show arithmetic means");
assert(/mean ms/.test(h), "unit row did not follow the mean selector");
console.log("ok  results expose mean in the requested statistic order");

ctx.setExpStat("p99");
R(snap3);
h = body.innerHTML;
assert(/2\.90/.test(h) && !/1\.73/.test(h), "statistic selector did not switch to p99");
assert(/p99 ms/.test(h), "unit row did not follow the selector");
console.log("ok  statistic selector switches every column");

const liveStats = ctx.statCells({
  p50: 1.0, p99: 2.0, mean: 1.2, std: 0.2, min: 0.5, max: 3.0, n: 2000,
});
const liveLabels = [...liveStats.matchAll(/<div class="k">([^<]+)(?:<|$)/g)]
  .map(match => match[1].trim());
assert.deepStrictEqual(liveLabels,
  ["P50", "P99", "MEAN", "STD", "MAX ⟨run⟩", "ABS jitter", "SAMPLES"],
  "live statistics have the wrong order: " + JSON.stringify(liveLabels));
assert(/class="stat jitter"[\s\S]*class="v">2\.5</.test(liveStats),
       "live ABS jitter must equal max minus min when no stored value is present: " + liveStats);
assert(/\.stats\s*\{[^}]*repeat\(7,/s.test(css),
       "the live statistics grid must make room for all seven values");
console.log("ok  live statistics match the Results order and include ABS jitter");

const hsbRes = Object.assign({}, res, {
  spans: Object.assign({}, res.spans, {
    transport: {n: 2000, p50: 18.5, p99: 19.5, std: 0.2, max: 20.0},
    readout: {n: 2000, p50: 15.8, p99: 16.1, std: 0.1, max: 16.5},
  }),
  metric_qualifications: Object.assign({}, res.metric_qualifications, {
    photon_to_memory: {status: "experimental",
      reasons: ["PTP evidence does not promote this cross-clock observation"]},
    sensor_readout: {status: "comparison-grade", reasons: []},
  }),
});
R({1: {bench: {queue: [q(11, "baseline", 1)], results: [hsbRes], run: null}}});
h = body.innerHTML;
assert(/mq-experimental/.test(h) && !/>EXP</.test(h),
       "HSB source observation needs unobtrusive per-metric diagnostic styling: " +
       h.slice(-900));
assert(/PTP evidence does not promote/.test(h), "metric reason must be available on hover");
assert(!/16\.10/.test(h), "technical Sensor Readout must not crowd the primary result table");
console.log("ok  metric qualification is visible while technical spans stay out of the table");

// --- 4. a result whose experiment was unregistered still shows -----------------------------------
R({1: {bench: {queue: [], results: [res], run: null}}});
h = body.innerHTML;
assert(/baseline/.test(h), "orphaned result dropped from the table");
assert(/No experiments registered yet/.test(h), "...while the queue above is correctly empty");
console.log("ok  orphaned results survive an unregister");

// A measured row keeps the name it was RECORDED under. Renaming the queue entry afterwards must
// not reach back and relabel history -- a table exported last week would stop matching.
// (setName is declared below; this predates it, so set the profile directly.)
vm.runInContext(`last[1] = {profile: {name: "H"}}`, ctx);
R({1: {bench: {queue: [{id: 11, label: "RENAMED LATER", repeats: 1, samples: 2000, config: {}}],
               results: [Object.assign({}, res, {label: "as measured"})], run: null}}});
h = body.innerHTML;
assert(/as measured/.test(h), "the results row must show its recorded label");
assert(!/H · RENAMED LATER/.test(h), "renaming must not rewrite an already-measured row: " + h);
assert(/RENAMED LATER/.test(h), "...while the registered table shows the new name");
console.log("ok  renaming affects future runs only, not measured rows");

// ...and it cannot be renamed at all once measured, so the two tables can never disagree.
h = body.innerHTML;
assert(/reglocked/.test(h), "a measured point's row must be marked frozen");
const lockedRow = h.slice(h.indexOf("reglocked"), h.indexOf("</tr>", h.indexOf("reglocked")));
assert((lockedRow.match(/disabled/g) || []).length >= 3,
       "label, repeats and samples must all be locked: " + lockedRow);
assert(/measured</.test(lockedRow), "and say why");
console.log("ok  a measured point is frozen, so the tables cannot diverge");

// An unmeasured point stays editable.
R({1: {bench: {queue: [{id: 12, label: "fresh", repeats: 1, samples: 2000, config: {}}],
               results: [], run: null}}});
h = body.innerHTML;
assert(!/reglocked/.test(h), "an unmeasured point must stay editable");
console.log("ok  an unmeasured point stays editable");

// The Experiments dot means NOT YET MEASURED, not merely registered -- otherwise it flashes
// forever on a bench whose whole matrix has already been run.
const dot = els["pending-dot"] || mkEl("pending-dot");
const U2 = ctx.updatePendingDot;
U2({1: {bench: {queue: [{id: 1, repeats: 1}], results: [], run: null}}});
assert(dot.hidden === false, "a registered, unrun point must light the dot");
U2({1: {bench: {queue: [{id: 1, repeats: 1}], results: [{experiment_id: 1}], run: null}}});
assert(dot.hidden === true, "a fully measured queue must NOT keep flashing");
U2({1: {bench: {queue: [{id: 1, repeats: 3}], results: [{experiment_id: 1}], run: null}}});
assert(dot.hidden === false, "1 of 3 repeats done is still outstanding");
console.log("ok  the Experiments dot tracks unmeasured points, not the queue length");

// --- 5. labels: a stored one wins, otherwise "<device>-<n>" resolved at render time ------------
//
// The device name is NOT stored with the point. Both tables have a device column of their own, and
// a name baked in at registration goes stale the moment someone renames the machine -- after which
// there is no string left to match on, which is the mess LABEL_VERSION = 2 had to migrate out of
// once already. Only the sequence number is stored.
const setName = (id, name) =>
  vm.runInContext(`last[${id}] = {profile: {name: ${JSON.stringify(name)}}}`, ctx);
const resFor = (hid, id, label, seq) => ({
  host_id: hid, experiment_id: id, label, seq, repeat: 1, repeats: 1, at: "2026-07-30 09:00:00",
  samples_target: 2000, short: false, aborted: null, clocks: {locked: true}, gaps: 0,
  deadline_miss_pct: 0, budget_ms: 16.67, config: {kernel: "roi"},
  spans: {compute: {n: 2000, p50: 1.0, p99: 2.0, std: 0.1, max: 3.0}},
});
setName(1, "Bench T7000");
setName(2, "Mini");
R({1: {bench: {queue: [], results: [resFor(1, 11, "baseline")], run: null}},
   2: {bench: {queue: [], results: [resFor(2, 21, "baseline")], run: null}}});
h = body.innerHTML;
assert(/>baseline</.test(h), "a stored label is used as-is: " + h.slice(-400));
assert(!/Bench T7000 · baseline/.test(h),
       "and NOT prefixed with the device -- that is its own column now");
assert(/Bench T7000/.test(h) && /Mini/.test(h), "each result row still names its device");
console.log("ok  a stored label stands alone, with the device in its own column");

// Auto-labelled points: numbered per device, named at render time.
R({1: {bench: {queue: [], results: [resFor(1, 11, "", 1), resFor(1, 12, "", 2)], run: null}},
   2: {bench: {queue: [], results: [resFor(2, 21, "", 1)], run: null}}});
h = body.innerHTML;
assert(/>Bench T7000-1</.test(h) && />Bench T7000-2</.test(h),
       "auto labels are <device>-<n>: " + h.slice(-500));
assert(/>Mini-1</.test(h), "numbering is per device, so each machine starts at 1");
console.log("ok  auto labels are <device>-<n>, numbered per device");

// Renaming the device follows through to the auto label, which is the whole point of not
// storing the name.
setName(1, "Renamed Box");
R({1: {bench: {queue: [], results: [resFor(1, 31, "", 7)], run: null}}});
assert(/>Renamed Box-7</.test(body.innerHTML),
       "a rename must reach the auto label: " + body.innerHTML.slice(-400));
console.log("ok  renaming a device renames its auto-labelled rows");

// A result carrying no seq at all (registered before this existed) still names itself.
R({1: {bench: {queue: [], results: [resFor(1, 41, "")], run: null}}});
assert(/>Renamed Box-1</.test(body.innerHTML), "a missing seq must fall back, not print blank");
console.log("ok  a point predating the sequence number still gets a name");

// --- 6. clock evidence in the Source Timestamp->Memory row header -------------------------------
const pill = mkEl("driftpill-1"), dnote = mkEl("driftnote-1");
const U = ctx.updateDrift;
assert(typeof U === "function", "updateDrift not defined");

// Webcam host: no bridge timestamp, so nothing to say at all.
U(1, {transport_available: false, clock: {}});
assert(pill.innerHTML === "" && dnote.innerHTML === "", "webcam host should show no drift pill");
console.log("ok  no drift pill on a host with no bridge timestamp");

// Still estimating.
U(1, {source: "roce", transport_available: true,
      clock: {span_s: 120, needs_s: 600, ready: false}});
assert(/measuring…\s*120\/600/.test(pill.innerHTML), "measuring pill missing: " + pill.innerHTML);
assert(/EXPERIMENTAL cross-clock observation/.test(dnote.innerHTML),
       "HSB qualification warning must not wait for drift convergence");
console.log("ok  pill reports the estimator warming up");

// Converged and healthy: pill only, no warning.
U(1, {source: "roce", transport_available: true,
      clock: {span_s: 700, ready: true, ppm: 0.01, ms_per_day: 0.9, drift_this_run_ms: 0}});
assert(/CLOCK DRIFT/.test(pill.innerHTML) && !/clkbad/.test(pill.innerHTML),
       "healthy clock should not be flagged: " + pill.innerHTML);
assert(/EXPERIMENTAL cross-clock observation/.test(dnote.innerHTML),
       "good clock-rate evidence must never qualify HSB absolute latency");
console.log("ok  healthy clock evidence does not promote HSB latency");

// Drifting: pill goes amber AND the row says what it costs.
U(1, {source: "roce", transport_available: true,
      clock: {span_s: 700, ready: true, ppm: 236, ms_per_day: 20390, drift_this_run_ms: 7.8}});
assert(/clkbad/.test(pill.innerHTML), "drifting clock not flagged: " + pill.innerHTML);
assert(/236 ppm/.test(pill.innerHTML), "ppm missing from pill");
assert(/EXPERIMENTAL cross-clock observation/.test(dnote.innerHTML), "consequence missing");
assert(/7\.8 ms clock-rate ramp/.test(dnote.innerHTML), "ramp estimate wrong: " + dnote.innerHTML);
console.log("ok  a drifting clock flags the pill and states the consequence");

// The pill is NOT in the host status strip any more.
assert(typeof ctx.gpuLoadHtml === "function", "gpuLoadHtml not reachable — check the name");
const chips = ctx.gpuLoadHtml({gpus: [], clocks: {}, transport_available: true,
                                           clock: {span_s: 700, ready: true, ppm: 236,
                                          ms_per_day: 20390, drift_this_run_ms: 7.8}});
assert(!/CLOCK DRIFT/.test(chips), "drift pill still in the status strip: " + chips);
console.log("ok  the status strip no longer carries the drift pill");

// --- 6b. Graphical Desktop is staged; GDM remains observed evidence ----------------------------
function controlsForGdm(state, multiGpu, hasDisplay = true) {
  const stateJson = JSON.stringify(state);
  for (const metric of ["h", "c", "p", "a", "t", "r"])
    if (!els[`rowtitle-${metric}-90`]) mkEl(`rowtitle-${metric}-90`);
  if (!els["flow-90"]) mkEl("flow-90");
  vm.runInContext(`
    last[90] = {
      status: "offline", reachable: true, graphics_enabled: ${stateJson},
      profile: {source: "sim", setup_complete: true, has_display: ${!!hasDisplay},
                device_family: "Test Device", known_family: true,
                capabilities: {separate_graphics_gpu: ${!!multiGpu}}},
      capabilities: {graphics_separate_gpu: ${!!multiGpu}}, distributed_built: true,
      gpus: ${multiGpu
        ? `[{index:0,name:"Thor iGPU",util:1},{index:1,name:"RTX dGPU",util:2}]`
        : `[{index:0,name:"RTX dGPU",util:2}]`},
      clocks: {}, bench: {queue: [], results: [], run: null}
    };
    panes[90] = {};
    ui[90] = {
      desired: {load:false, cam:false, depth:false, application_id:"critical-path",
        graphical_desktop:true,
        distributed:false, mps:false, rtos:false, pin:false, greenctx:false, critical_sms:0,
        kernel:"roi", bodies:65536, ai_size:714, ai_model:"DA3-BASE", igpu:false,
        source:"sim", sim_transport:"memory", sim_width:1920, sim_height:1080,
        sim_bytes:0, sim_fps:60, sim_chunk:8192, transport:"auto", hsb_digital_gain:4,
        video_format:"MJPG", video_width:1920, video_height:1080, video_fps:30},
      applied: {load:false, cam:false, depth:false, application_id:"critical-path",
        graphical_desktop:true,
        distributed:false, mps:false, rtos:false, pin:false, greenctx:false, critical_sms:0,
        kernel:"roi", bodies:65536, ai_size:714, ai_model:"DA3-BASE", igpu:false,
        source:"sim", sim_transport:"memory", sim_width:1920, sim_height:1080,
        sim_bytes:0, sim_fps:60, sim_chunk:8192, transport:"auto", hsb_digital_gain:4,
        video_format:"MJPG", video_width:1920, video_height:1080, video_fps:30},
      sections: {cfg:true, knobs:true}, pendingStart:false, pendingStop:false
    };
  `, ctx);
  ctx.refresh(90);
  return els["controls-90"].innerHTML;
}

const activeGdm = controlsForGdm(true, true);
assert(/data-tip="Device family"/.test(ctx.deviceFamilyChip(90)),
       "the device-family tooltip must remain the requested two-word label");
assert(/measurement GPU utilization and power, sampled every 5 seconds; this does not prove desktop isolation\./
         .test(ctx.gpuLoadHtml(vm.runInContext(`last[90]`, ctx))),
       "GPU status tooltips must remain one concise sentence");
assert(/Run experiment live under current setting/.test(els["actions-90"].innerHTML) &&
       /Register an experiment under current setting\. Registered experiments can be found in Experiments page\./
         .test(els["bench-90"].innerHTML),
       "Run and Register Experiment must retain their concise requested tooltips");
assert(/How many experiments are registered for this device\./.test(els["bench-90"].innerHTML) &&
       !/How many points/.test(els["bench-90"].innerHTML),
       "the registered-count tooltip must say experiments, never points");
assert(/Enable Holoviz for camera view\. Requires graphical desktop to be enabled\. Graphics activity can impact compute\./
         .test(activeGdm) &&
       /Enable Holoviz for depth map view\. Requires graphical desktop to be enabled\. Graphics activity can impact compute\./
         .test(activeGdm),
       "Camera and Depth Map must retain concise Holoviz-impact tooltips");
ctx.drawFlow(90, vm.runInContext(`last[90]`, ctx), vm.runInContext(`ui[90].desired`, ctx));
assert(/Measures from receiver observation through frame preparation/.test(els["rowtitle-h-90"].dataset.tip) &&
       /Measures GPU elapsed time through completed frame preparation/.test(els["rowtitle-g-90"].dataset.tip) &&
       /Measures tf − t1/.test(els["rowtitle-p-90"].dataset.tip) &&
       /Measures accepted AI frames from processing start/.test(els["rowtitle-a-90"].dataset.tip) &&
       els["rowtitle-h-90"].dataset.tip.length < 320 &&
       els["rowtitle-g-90"].dataset.tip.length < 220 &&
       els["rowtitle-p-90"].dataset.tip.length < 220 &&
       els["rowtitle-a-90"].dataset.tip.length < 300,
       "live-curve tooltips must remain concise one- or two-sentence measurement descriptions");
assert(/Graphical Desktop/.test(activeGdm) &&
       /aria-label="Graphical Desktop ON"/.test(activeGdm) &&
       /gdmstate active">Device now: active</.test(activeGdm),
       "requested and observed desktop states must both be visible: " + activeGdm.slice(0, 1400));
assert(!/<span class="rowlabel">Application<\/span>/.test(activeGdm),
       "the redundant Application row must stay hidden while only the reference app exists");
assert(/does not change the device immediately/i.test(activeGdm) && /always restores GDM ON/.test(activeGdm),
       "the staged lifecycle contract must be explicit");
assert(!/70\s*(?:ms|%)|3\.15\s*ms|zero spikes/i.test(activeGdm),
       "historical measurements must not be presented as a general GDM fact");
vm.runInContext(`ui[90].desired.kernel = "nbody"; panes[90].lastCtlKey = null`, ctx);
ctx.refresh(90);
assert(/Adjust the number of bodies using the slider\./.test(els["controls-90"].innerHTML),
       "N-Body slider must retain its one-sentence tooltip");
vm.runInContext(`ui[90].desired.load = true; ui[90].desired.ai_model = "DA3-SMALL"; panes[90].lastCtlKey = null`, ctx);
ctx.refresh(90);
assert(/Depth Anything V3 with SMALL backbone \(80M parameters\)\./.test(els["controls-90"].innerHTML),
       "DA3-SMALL must show its concise selected-model tooltip");
vm.runInContext(`ui[90].desired.ai_model = "DA3-BASE"; panes[90].lastCtlKey = null`, ctx);
ctx.refresh(90);
assert(/Depth Anything V3 with BASE backbone \(120M parameters\)\./.test(els["controls-90"].innerHTML),
       "DA3-BASE must show its concise selected-model tooltip");
const activeWorkload = els["controls-90"].innerHTML;
assert(/Input &amp; Workload/.test(activeGdm) && /Runtime Settings/.test(activeGdm) &&
       !/App Configuration|<summary>Knobs<\/summary>/.test(activeGdm),
       "the two host sections must use the simplified names");
assert(activeGdm.indexOf("Graphical Desktop") > activeGdm.indexOf("Runtime Settings"),
       "Graphical Desktop must live in Runtime Settings, not Input & Workload");
assert(activeGdm.indexOf("Graphical Desktop") < activeGdm.indexOf("Topology & Process"),
       "Graphical Desktop must be the first Runtime Settings row");
assert(/Topology & Process/.test(activeGdm) && /MPS: N\/A/.test(activeGdm) &&
       /MPS systematically turns on distributed topology\. Check app graph for distributed topology\./
         .test(activeGdm),
       "Topology & Process must retain the disabled MPS placeholder and requested tooltip");
assert(activeGdm.indexOf("Topology & Process") < activeGdm.indexOf("Operators") &&
       activeGdm.indexOf("Operators") < activeGdm.indexOf("Scheduler") &&
       activeGdm.indexOf("Scheduler") < activeGdm.indexOf("GPU Isolation"),
       "Runtime Settings rows must keep the requested conceptual order");
const topologyRow = activeGdm.slice(activeGdm.indexOf("Topology & Process"),
                                    activeGdm.indexOf("Operators"));
assert(!/Single Process|OS Process|PM-QoS: (?:Off|Target)/.test(topologyRow) &&
       /Distributed/.test(topologyRow) && />PM-QoS<\//.test(topologyRow) &&
       /MPS: N\/A/.test(topologyRow) &&
       /Run application fragments in different processes, communication via UCXX\. See app graph for details when button is enabled\./
         .test(topologyRow) &&
       /Controls process topology, process wake-up latency, and process-level GPU sharing\./
         .test(activeGdm) &&
       /\.rowlabel[^}]*flex:\s*0 0 145px[^}]*min-width:\s*145px/s.test(css),
       "Topology & Process must combine its three controls under one fixed label column");
ctx.setTopology(90, true);
assert(vm.runInContext(`ui[90].desired.distributed`, ctx) === true &&
       /knob-on[^>]*[\s\S]*?>Distributed<\//.test(els["controls-90"].innerHTML),
       "Distributed must be one toggle: on selects distributed, off means single process");
ctx.setTopology(90, false);
ctx.setPmQosMode(90, "target");
assert(vm.runInContext(`ui[90].desired.scheduling.pm_qos_latency_us`, ctx) === 0 &&
       /knob-on[^>]*[\s\S]*?>PM-QoS<\//.test(els["controls-90"].innerHTML) &&
       /aria-label="PM-QoS target in microseconds"/.test(els["controls-90"].innerHTML),
       "PM-QoS must stage zero by default and expose its microsecond target when enabled");
ctx.setPmQos(90, "250");
assert(vm.runInContext(`ui[90].desired.scheduling.pm_qos_latency_us`, ctx) === 250,
       "the visible PM-QoS input must stage a bounded microsecond target");
ctx.setPmQos(90, "2000000");
assert(vm.runInContext(`ui[90].desired.scheduling.pm_qos_latency_us`, ctx) === 1000000,
       "the PM-QoS UI must enforce the request contract's upper bound");
ctx.setPmQosMode(90, "off");
assert(vm.runInContext(`ui[90].desired.scheduling.pm_qos_latency_us`, ctx) === null,
       "PM-QoS off must remove the process latency request");
assert(/Graphics on iGPU: N\/A/.test(activeGdm),
       "GPU Isolation must retain the disabled Graphics on iGPU placeholder");
assert((activeGdm.match(/class="pagebtn gearbtn/g) || []).length === 2 &&
       /Operators/.test(activeGdm) && /Scheduler/.test(activeGdm) && /GPU Isolation/.test(activeGdm),
       "Runtime Settings must expose Operators and Scheduler advanced groups");
assert(!/>Recommended<\/span>|CPU Scheduling|Scheduler & Flow/.test(activeGdm) &&
       /EBS · 3 workers · normal dispatcher/.test(activeGdm),
       "the compact view must omit status pills and show a concise scheduler summary");
assert(!/Worker Pool|Pin to CPU\(s\)|Queue stealing/.test(activeGdm),
       "fine-grained controls must not crowd the compact host view");
const operatorRow = activeGdm.slice(activeGdm.indexOf("Operators"), activeGdm.indexOf("Scheduler"));
assert(operatorRow.indexOf("SCHED_FIFO, Pin Core &amp; Worker") < operatorRow.indexOf("⚙") &&
       operatorRow.indexOf("⚙") < operatorRow.indexOf("Critical shared/other"),
       "Operators must show preset, gear, then concise current configuration");
assert(/Controls worker pools, CPU affinity, scheduling policy, and fan-out queues/.test(activeGdm) &&
       /separate EBS dispatcher to FIFO\/99 on CPU 5 so it outranks the FIFO workers/.test(operatorRow),
       "Operators tooltips must explain the row and the preset's cross-setting dependency");
const schedulerRow = activeGdm.slice(activeGdm.indexOf("Scheduler"), activeGdm.indexOf("GPU Isolation"));
assert(schedulerRow.indexOf("EventBasedScheduler (default)") < schedulerRow.indexOf("⚙") &&
       schedulerRow.indexOf("⚙") < schedulerRow.indexOf("EBS · 3 workers"),
       "Scheduler must show default selector, gear, then concise current configuration");
assert(/GreedyScheduler checks work on one thread; EventBasedScheduler dispatches ready work across workers\./
         .test(activeGdm),
       "Scheduler row must have a concise title tooltip");
assert(/\.btn\.ph\s*\{[^}]*opacity:\s*1[^}]*border-style:\s*dashed/s.test(css) &&
       !/\.btn\.ph\s*\{\s*opacity:\s*\.5/.test(css),
       "disabled button tooltips must not inherit translucent placeholder opacity");
assert(/\.pagebtn\.tip\[disabled\]\s*\{[^}]*opacity:\s*1/s.test(css) &&
       /\.tip\s*\{[^}]*opacity:\s*1\s*!important/s.test(css) &&
       /\.gpuload\.dimgpu\s*\{[^}]*background:[^}]*border-color:/s.test(css) &&
       !/\.gpuload\.dimgpu\s*\{[^}]*opacity:/s.test(css),
       "disabled and secondary-GPU tooltip triggers must use colors, never inherited opacity");
assert(/@media \(max-width: 620px\)/.test(css) && /aria-modal="true"/.test(html) &&
       /aria-label="Close advanced settings"/.test(html),
       "the advanced drawer must remain responsive and keyboard/screen-reader labelled");

ctx.openRuntimeAdvanced(90, "operators");
let executionControls = els["runtime-body"].innerHTML;
assert(/Critical path operators group/.test(executionControls) &&
       /AI path operators group/.test(executionControls) && /Worker pool/.test(executionControls) &&
       /Fan-out receiver ports/.test(executionControls) && /Critical path/.test(executionControls) &&
       /AI path/.test(executionControls) && /Pin to CPU/.test(executionControls) &&
       !/id="rt-critical-cpus"/.test(executionControls),
       "Operators advanced settings must contain operator groups and fan-out receiver ports");
assert(/Normal \(SCHED_OTHER\) has no real-time priority\. FIFO and RR use priority; Deadline uses a timing budget\./
         .test(executionControls),
       "operator policy tooltip must distinguish RR priority from Deadline timing fields");
assert(/Shared means no dedicated worker threads\. Dedicated gives this group its own workers; CPU pinning is separate\./
         .test(executionControls) &&
       /Off means unpinned\. On pins dedicated workers to the shown CPUs; examples: 4 or 4-7\./
         .test(executionControls),
       "operator worker and CPU-pinning tooltips must make unpinned and dedicated states explicit");
assert(/SCHED_FIFO[^>]* disabled|value="fifo"[^>]* disabled/.test(executionControls),
       "unsupported real-time policies must be disabled in the advanced drawer");
ctx.runtimeOperatorSet("critical", "pool", "dedicated");
ctx.runtimeOperatorSet("critical", "cpu_pin", true);
ctx.runtimeOperatorSet("critical", "cpu_set", "7,8");
assert.strictEqual(vm.runInContext(`ui[90].desired.scheduling.roles.critical.pool`, ctx), "shared",
                   "advanced edits must remain drawer-local before Apply");
ctx.closeRuntimeAdvanced();
assert.strictEqual(vm.runInContext(`ui[90].desired.scheduling.roles.critical.pool`, ctx), "shared",
                   "Cancel/close must discard an Operators draft");
ctx.openRuntimeAdvanced(90, "operators");
ctx.runtimeOperatorSet("critical", "pool", "dedicated");
ctx.runtimeOperatorSet("critical", "cpu_pin", true);
assert(/id="rt-critical-cpus"[^>]*value="7"/.test(els["runtime-body"].innerHTML),
       "enabling critical-operator pinning must show the editable CPU 7 starting value");
ctx.runtimeOperatorSet("ai", "pool", "dedicated");
ctx.runtimeOperatorSet("ai", "cpu_pin", true);
assert(/id="rt-ai-cpus"[^>]*value="9"/.test(els["runtime-body"].innerHTML),
       "enabling AI-operator pinning must show the editable CPU 9 starting value");
ctx.closeRuntimeAdvanced();
ctx.openRuntimeAdvanced(90, "operators");
ctx.runtimeOperatorSet("critical", "pool", "dedicated");
ctx.runtimeOperatorSet("critical", "cpu_pin", true);
ctx.runtimeOperatorSet("critical", "cpu_set", "7,8");
assert(ctx.applyRuntimeAdvanced(), "a valid Operators draft should apply");
assert.strictEqual(vm.runInContext(`ui[90].desired.scheduling.roles.critical.pool`, ctx), "dedicated");
assert.deepStrictEqual(
  Array.from(vm.runInContext(`ui[90].desired.scheduling.roles.critical.cpu_set`, ctx)), [7, 8],
  "Apply must stage dedicated workers and their CPU affinity");
assert(!/knob-on[^>]*>SCHED_FIFO, Pin Core/.test(els["controls-90"].innerHTML),
       "a custom Operators configuration must leave the preset button off");
ctx.openRuntimeAdvanced(90, "operators");
ctx.resetRuntimeAdvanced();
assert.strictEqual(vm.runInContext(`ui[90].desired.scheduling.roles.critical.pool`, ctx), "dedicated",
                   "Reset to defaults must remain a draft until Apply");
ctx.applyRuntimeAdvanced();
assert.strictEqual(vm.runInContext(`ui[90].desired.scheduling.roles.critical.pool`, ctx), "shared");
ctx.openRuntimeAdvanced(90, "operators");
ctx.runtimeOperatorSet("critical", "pool", "dedicated");
ctx.runtimeOperatorSet("critical", "cpu_pin", true);
ctx.runtimeOperatorSet("critical", "cpu_set", "7");
ctx.runtimeOperatorSet("ai", "pool", "dedicated");
ctx.runtimeOperatorSet("ai", "cpu_pin", true);
ctx.runtimeOperatorSet("ai", "cpu_set", "7");
assert(!ctx.applyRuntimeAdvanced() && /overlaps/.test(els["runtime-error"].textContent),
       "overlapping CPU assignments must block Apply with a concise error");
ctx.closeRuntimeAdvanced();
ctx.openRuntimeAdvanced(90, "scheduler");
assert(/Number of EventBasedScheduler worker threads\./.test(els["runtime-body"].innerHTML) &&
       /Lets idle workers take ready work from other worker queues\./.test(els["runtime-body"].innerHTML) &&
       /immediately continue when its post-run check finds more ready work\./.test(els["runtime-body"].innerHTML) &&
       /Writes scheduler performance statistics to the runtime log\./.test(els["runtime-body"].innerHTML),
       "every EventBasedScheduler advanced row must retain one concise tooltip");
ctx.runtimeSchedulerSet("ebs", "workers", "5");
assert(vm.runInContext(`ui[90].desired.scheduling.scheduler.event_based.worker_threads`, ctx) === 3,
       "scheduler edits must remain drawer-local before Apply");
ctx.applyRuntimeAdvanced();
assert(vm.runInContext(`ui[90].desired.scheduling.scheduler.event_based.worker_threads`, ctx) === 5 &&
       /EBS · 5 workers/.test(els["controls-90"].innerHTML),
       "Scheduler Apply must stage the draft and update the compact summary");
ctx.openRuntimeAdvanced(90, "scheduler");
ctx.resetRuntimeAdvanced(); ctx.applyRuntimeAdvanced();
assert(vm.runInContext(`ui[90].desired.scheduling.scheduler.event_based.worker_threads`, ctx) === 3,
       "Scheduler Reset must restore the universal baseline after Apply");
ctx.openRuntimeAdvanced(90, "operators");
ctx.runtimeDrawerBenchmarkLock(true);
assert(els["runtime-drawer"].hidden && els["runtime-scrim"].hidden,
       "a benchmark start must discard and close an open advanced drawer");
ctx.openRuntimeAdvanced(90, "operators");
ctx.runtimeDrawerKeydown({key: "Escape"});
assert(els["runtime-drawer"].hidden, "Escape must discard and close an advanced drawer");
ctx.openRuntimeAdvanced(90, "operators");
ctx.runtimeDrawerClick({target: {id: "runtime-scrim"}});
assert(els["runtime-drawer"].hidden, "clicking the scrim must discard and close an advanced drawer");
ctx.openRuntimeAdvanced(90, "operators");
ctx.runtimeDrawerClick({target: {id: "runtime-cancel"}});
assert(els["runtime-drawer"].hidden, "Cancel must discard and close an advanced drawer");
console.log("ok  layered operator settings are compact, transactional, and resettable");

vm.runInContext(`last[90].profile.capabilities.rt_kernel = true`, ctx);
ctx.refresh(90);
ctx.setOperatorPreset(90);
assert(vm.runInContext(`ui[90].desired.scheduling.scheduler.type`, ctx) === "event_based" &&
       vm.runInContext(`ui[90].desired.scheduling.dispatcher.policy`, ctx) === "fifo" &&
       vm.runInContext(`ui[90].desired.scheduling.dispatcher.priority`, ctx) === 99 &&
       vm.runInContext(`ui[90].desired.scheduling.dispatcher.cpu`, ctx) === 5 &&
       vm.runInContext(`ui[90].desired.scheduling.roles.critical.policy`, ctx) === "fifo" &&
       vm.runInContext(`ui[90].desired.scheduling.roles.critical.priority`, ctx) === 80 &&
       vm.runInContext(`ui[90].desired.scheduling.roles.critical.cpu_set[0]`, ctx) === 7 &&
       vm.runInContext(`ui[90].desired.scheduling.roles.ai.pool`, ctx) === "shared" &&
       /knob-on[^>]*[\s\S]*SCHED_FIFO, Pin Core &amp; Worker/.test(els["controls-90"].innerHTML),
       "the Operators preset must stage the complete valid FIFO/pinning configuration");
ctx.openRuntimeAdvanced(90, "operators");
ctx.runtimeOperatorSet("flow-ai", "mode", "keep_latest");
ctx.applyRuntimeAdvanced();
assert(/btn toggle tip (?!knob-on)[^>]*[\s\S]*?SCHED_FIFO, Pin Core &amp; Worker/.test(
         els["controls-90"].innerHTML),
       "applying an Operators override must turn the preset button off");
ctx.setSchedulerPreset(90, "greedy");
assert(vm.runInContext(`ui[90].desired.scheduling.scheduler.type`, ctx) === "greedy" &&
       vm.runInContext(`ui[90].desired.scheduling.scheduler.greedy.check_recession_period_ms`, ctx) === 0 &&
       vm.runInContext(`ui[90].desired.scheduling.roles.critical.pool`, ctx) === "shared",
       "the GreedyScheduler default choice must stage its standard valid configuration");
ctx.openRuntimeAdvanced(90, "scheduler");
assert(/EBS dispatcher[\s\S]*Unavailable with GreedyScheduler/.test(els["runtime-body"].innerHTML),
       "the Scheduler drawer must gray out EBS dispatcher controls for GreedyScheduler");
ctx.closeRuntimeAdvanced();
ctx.setSchedulerPreset(90, "event_based");
ctx.openRuntimeAdvanced(90, "scheduler");
assert(/Normal has no real-time priority; FIFO and RR use priority\. Deadline is not suitable here\./
         .test(els["runtime-body"].innerHTML),
       "dispatcher policy tooltip must state the RR and Deadline field contract");
assert(/Off means unpinned\. On pins the EBS dispatcher to the shown CPU\./
         .test(els["runtime-body"].innerHTML),
       "dispatcher pinning tooltip must state both affinity states explicitly");
ctx.runtimeSchedulerSet("dispatcher", "cpu_pin", true);
assert(/id="rt-dispatcher-cpu"[^>]*value="5"/.test(els["runtime-body"].innerHTML),
       "enabling dispatcher pinning must show the editable CPU 5 starting value");
ctx.closeRuntimeAdvanced();
console.log("ok  operator and scheduler presets stage complete valid defaults");

const inactiveGdm = controlsForGdm(false, false);
assert(/gdmstate inactive">Device now: inactive</.test(inactiveGdm) &&
       /aria-label="Graphical Desktop ON"/.test(inactiveGdm),
       "observed inactive state must not change the staged ON default");

const unknownGdm = controlsForGdm(null, true);
assert(/gdmstate unknown">Device now: unknown</.test(unknownGdm) &&
       /aria-label="Graphical Desktop ON"/.test(unknownGdm),
       "unknown observed state must remain distinct from staged intent");
const noViewerDisplay = controlsForGdm(false, false, false);
assert(/aria-label="Graphical Desktop ON">ON<\/button>/.test(noViewerDisplay),
       "GDM must remain a benchmark axis when viewers have no usable display");
assert(/No usable display is configured for viewers/.test(noViewerDisplay),
       "viewer availability must remain separate from the GDM service state");
vm.runInContext(`toggle(90, "graphical_desktop")`, ctx);
assert(vm.runInContext(`ui[90].desired.graphical_desktop`, ctx) === false,
       "the button must stage OFF without issuing an immediate host-control request");

const inventoryTip = ctx.gpuLoadHtml({__hostId: 90, gpus: [
  {index: 0, name: "Thor iGPU", util: 1}, {index: 1, name: "RTX dGPU", util: 2}
]});
assert(/sampled every 5 seconds; this does not prove desktop isolation/.test(inventoryTip) &&
       !/Live duty cycle[\s\S]*AI workload/.test(inventoryTip),
       "GPU status chips must describe inventory without asserting isolation");
console.log("ok  graphical desktop staging is distinct from observed GDM evidence");

vm.runInContext(`
  last[90].profile.greenctx = {
    total:48, step:4, min:4, default_critical:16
  };
  last[90].profile.capabilities.greenctx = true;
  ui[90].desired.greenctx = true;
  ui[90].desired.critical_sms = 16;
`, ctx);
ctx.refresh(90);
const sparkSplits = els["controls-90"].innerHTML;
assert(/Split GPU SMs between critical-path CUDA work \(capture\/frame prep and ROI or N-Body\) and AI-path CUDA work \(preprocessing and inference\)\. Not all combinations are accepted at runtime\./
         .test(sparkSplits),
       "Green Context tooltip must be concise and name the bound CUDA work");
assert(/type="range"/.test(sparkSplits) && /min="4"/.test(sparkSplits) &&
       /max="44"/.test(sparkSplits) && /step="4"/.test(sparkSplits) &&
       /type="number"/.test(sparkSplits) && /min="1"/.test(sparkSplits) &&
       /max="47"/.test(sparkSplits) && /step="1"/.test(sparkSplits) &&
       />16<\/b> critical \/ [\s\S]*>32<\/b> rest/.test(sparkSplits),
       "GPU Isolation must show the inline Green Context slider and exact input: " +
       sparkSplits.slice(-1800));
ctx.setSmsExactInline(90, 7);
assert(vm.runInContext(`ui[90].desired.critical_sms`, ctx) === 7,
       "the inline exact input must stage the whole-SM request");
for (const critical of [1, 7, 47]) {
  ctx.setSmsExactInline(90, critical);
  assert(vm.runInContext(`ui[90].desired.critical_sms`, ctx) === critical,
       `the exact Spark input must preserve ${critical}/${48 - critical}`);
}
ctx.setSmsExactInline(90, 999);
assert(vm.runInContext(`ui[90].desired.critical_sms`, ctx) === 47,
       "the inline exact input must clamp to total-minus-one");
console.log("ok  Green Context inline slider and exact input remain bounded");

vm.runInContext(`ui[90].pendingStart = true; ui[90].pendingSince = 1;
  last[90].last_launch_error = "green context activation failed";
  last[90].last_launch_error_at = 2;`, ctx);
assert(ctx.displayStatus(90, vm.runInContext(`last[90]`, ctx)) === "failed" &&
       /Check Logs for details/.test(vm.runInContext(`ui[90].runFailure`, ctx)),
       "a live runtime rejection must become a failed status with Logs guidance");
vm.runInContext(`ui[90].runFailure = null; last[90].last_launch_error = null;
  ui[90].pendingStart = false;`, ctx);
console.log("ok  live runtime rejection becomes a failed status with log guidance");

ctx.drawFlow(90, vm.runInContext(`last[90]`, ctx), vm.runInContext(`ui[90].desired`, ctx));
const flowGraph = els["flow-90"].innerHTML;
assert(/<text class="band" x="436" y="12"[^>]*>Critical Path<\/text>/.test(flowGraph) &&
       /<rect class="node [^"]+" x="436" y="19" width="96" height="42"/.test(flowGraph),
       "Critical Path must be aligned directly above its N-Body/critical node: " +
       flowGraph.slice(0, 900));
console.log("ok  Critical Path label is aligned with the critical-workload node");

// --- 6c. host-span applications are selectable viewers, never dashboard launch targets --------
// A custom application can describe a topology for which this host has no reference launcher
// build. That must not stop someone selecting and inspecting its finalized artifact: the topology
// is provenance, while host-span-artifact is an observe-only runner contract.
vm.runInContext(`APPLICATIONS.push({
  id: "custom-observer", label: "Custom Holoscan App", topology: "distributed",
  runner_adapter: "host-span-artifact", source_ids: ["synthetic"], workload_ids: [],
  metric_ids: ["critical_host_path"]
})`, ctx);
vm.runInContext(`
  last[91] = {
    status: "offline", reachable: true, application_id: "custom-observer",
    runner_adapter: "host-span-artifact", run_id: "run_91_20260807T120000Z",
    manifest_status: "verified", manifest_error: "", artifact_finalized: true,
    effective_config: {effective_source: "synthetic", expected_samples: 2000,
      sample_start: 100, record_count: 1998},
    host_span_qualification: {status: "experimental", reason: "observe-only ceiling",
      valid_records: 1995, invalid_records: 2, dropped_records: 1},
    invalid_records: 2, host_span_dropped_records: 1,
    graphics_enabled: null, distributed_built: false, knobs: [],
    profile: {source: "sim", setup_complete: true, capabilities: {}},
    capabilities: {}, gpus: [], clocks: {}, bench: {queue: [], results: [], run: null}
  };
  panes[91] = {};
  ui[91] = {
    desired: {load:false, cam:false, depth:false, application_id:"critical-path",
      distributed:false, mps:false, rtos:false, pin:false, greenctx:false, critical_sms:0,
      kernel:"roi", bodies:65536, ai_size:714, ai_model:"DA3-BASE", igpu:false,
      source:"sim", sim_transport:"memory", sim_width:1920, sim_height:1080,
      sim_bytes:0, sim_fps:60, sim_chunk:8192, transport:"auto", hsb_digital_gain:4,
      video_format:"MJPG", video_width:1920, video_height:1080, video_fps:30},
    applied: {load:false, cam:false, depth:false, application_id:"critical-path",
      distributed:false, mps:false, rtos:false, pin:false, greenctx:false, critical_sms:0,
      kernel:"roi", bodies:65536, ai_size:714, ai_model:"DA3-BASE", igpu:false,
      source:"sim", sim_transport:"memory", sim_width:1920, sim_height:1080,
      sim_bytes:0, sim_fps:60, sim_chunk:8192, transport:"auto", hsb_digital_gain:4,
      video_format:"MJPG", video_width:1920, video_height:1080, video_fps:30},
    sections: {cfg:true, knobs:true}, pendingStart:false, pendingStop:false
  };
`, ctx);
ctx.refresh(91);

let observerState = vm.runInContext(`({
  desired: ui[91].desired.application_id,
  applied: ui[91].applied.application_id,
  distributed: ui[91].desired.distributed
})`, ctx);
assert.deepStrictEqual(JSON.parse(JSON.stringify(observerState)), {
  desired: "custom-observer", applied: "custom-observer", distributed: true
}, "a newly observed artifact must select its catalog application without looking dirty");

let observerControls = els["controls-91"].innerHTML;
let observerOption = observerControls.match(
  /<option value="custom-observer"[^>]*>[^<]*<\/option>/);
assert(observerOption && / selected/.test(observerOption[0]) && !/ disabled/.test(observerOption[0]),
       "the observed app must be selected and viewable even without a distributed launcher: " +
       (observerOption || observerControls.slice(0, 1000)));
assert(/Custom Holoscan App \(observe only\)/.test(observerOption[0]),
       "the application selector must identify the observe-only contract");
assert(/artifactstatus experimental[^>]*>EXPERIMENTAL</.test(observerControls) &&
       /run_91_20260807T120000Z/.test(observerControls) &&
       /synthetic/.test(observerControls) && /2000 expected/.test(observerControls) &&
       /1995 valid · 2 invalid · 1 dropped/.test(observerControls) &&
       /observe-only ceiling/.test(observerControls),
       "the observer must expose run/source/sample/outcome/qualification evidence: " +
       observerControls);
assert(!/Desktop graphics|Critical Workload|AI Workload|CUDA Green Context|Source Configuration/.test(
         observerControls),
       "reference source, graphics, workload and knob controls must not leak into observer mode");
assert(els["flow-91"].hidden === true && els["flow-91"].innerHTML === "",
       "the built-in operator graph must be absent while observing a custom artifact");
assert(els["logsec-91"].hidden === true,
       "the built-in systemd journal control must not masquerade as the custom app's log");
assert(/Newest artifact only; older runs are not browsable/.test(observerControls) &&
       /restart the dashboard and reload this page/.test(observerControls),
       "newest-only and catalog-reload behavior must be explicit");

let observerActions = els["actions-91"].innerHTML;
assert((observerActions.match(/<button/g) || []).length === 2 &&
       (observerActions.match(/ disabled/g) || []).length === 2 &&
       !/onclick=/.test(observerActions),
       "observe-only Run and Stop must be inert: " + observerActions);
assert(/Observe only/.test(observerActions) && /newest finalized artifact appears here/.test(observerActions),
       "the disabled actions must explain how data reaches the dashboard: " + observerActions);
assert(els["bench-91"].innerHTML === "",
       "the reference benchmark-registration form must be hidden in observer mode");

// The action repaint key includes the application. Switching away from an observer must restore
// normal controls immediately, rather than leaving the disabled observer row until status moves.
ctx.setApplication(91, "critical-path");
assert(vm.runInContext(`ui[91].desired.application_id`, ctx) === "critical-path",
       "a colleague must be able to select a launchable catalog app after viewing an artifact");
assert(/onclick="apply\(91\)"/.test(els["actions-91"].innerHTML) &&
       !/Observe only/.test(els["actions-91"].innerHTML),
       "launch controls must return as soon as a launchable app is selected");
assert(/Graphical Desktop/.test(els["controls-91"].innerHTML) &&
       /Critical Workload/.test(els["controls-91"].innerHTML) &&
       els["flow-91"].hidden === false && /<svg/.test(els["flow-91"].innerHTML) &&
       els["logsec-91"].hidden === false,
       "reference configuration and graph must return on the selection event itself");

// Disabled buttons are the visible contract; these guards cover stale DOM and console calls too.
ctx.setApplication(91, "custom-observer");
vm.runInContext(`
  _observerOriginal = {ctl, benchPost, toast};
  _observerCalls = {ctl: 0, bench: 0, toast: 0};
  ctl = function () { _observerCalls.ctl++; return Promise.resolve({}); };
  benchPost = function () { _observerCalls.bench++; return Promise.resolve({}); };
  toast = function () { _observerCalls.toast++; };
`, ctx);
ctx.apply(91);
ctx.stop(91);
ctx.registerExperiment(91);
const observerCalls = vm.runInContext(`_observerCalls`, ctx);
assert(observerCalls.ctl === 0 && observerCalls.bench === 0 && observerCalls.toast === 3,
       "observe-only guards must reject launch, stop and registration before any API call");
assert(vm.runInContext(`!ui[91].pendingStart && !ui[91].pendingStop`, ctx),
       "rejected observer actions must not leave optimistic pending state behind");
vm.runInContext(`
  ctl = _observerOriginal.ctl;
  benchPost = _observerOriginal.benchPost;
  toast = _observerOriginal.toast;
`, ctx);
console.log("ok  host-span applications are selectable, reflected and observe-only");

// A rejected artifact deliberately has no trusted application_id. The backend still marks the
// runner contract, which must force an INVALID observer view without relabelling it as the previous
// reference app. Error text is escaped because it originated outside the browser.
ctx.setApplication(91, "critical-path");
vm.runInContext(`
  last[91].application_id = "critical-path";
  last[91].runner_adapter = "host-span-artifact";
  last[91].run_id = "run_91_rejected";
  last[91].manifest_status = "invalid";
  last[91].manifest_error = "bad <manifest> & identity";
  last[91].artifact_finalized = false;
  last[91].effective_config = {};
  last[91].host_span_qualification = null;
  last[91].invalid_records = 0;
  last[91].host_span_dropped_records = 0;
`, ctx);
ctx.refresh(91);
observerControls = els["controls-91"].innerHTML;
assert(/artifactstatus invalid[^>]*>INVALID</.test(observerControls) &&
       /run_91_rejected/.test(observerControls) &&
       /application identity unavailable/.test(observerControls),
       "a rejected artifact must surface as an unidentified INVALID observation: " +
       observerControls);
assert(/Manifest error:<\/b> bad &lt;manifest&gt; &amp; identity/.test(observerControls) &&
       !/bad <manifest>/.test(observerControls),
       "manifest_error must be visible and HTML-escaped: " + observerControls);
assert(ctx.measureEmptyReason(vm.runInContext(`last[91]`, ctx), "h") ===
       "Artifact rejected — bad <manifest> & identity",
       "custom artifact failure recovery must replace the reference start-app empty message");
assert(Object.values(ctx.measureAvailability(vm.runInContext(`last[91]`, ctx)))
       .every(reason => /Artifact rejected/.test(reason)),
       "an invalid artifact with no trusted app must not expose the previous app's metric set");

// Deliberately choosing a launchable app dismisses this rejected artifact key. A same-key stream
// repaint must not snap the colleague back into the observer pane.
ctx.setApplication(91, "critical-path");
ctx.refresh(91);
assert(/Graphical Desktop/.test(els["controls-91"].innerHTML) &&
       /onclick="apply\(91\)"/.test(els["actions-91"].innerHTML),
       "a launchable selection must remain restored after another tick of the same invalid artifact");
console.log("ok  rejected host-span artifacts are explicit, escaped and recoverable");

// --- 7. the Source row -------------------------------------------------------------------------
// It is a READOUT now: a dropdown, a detection-state glyph, and a gear. No input box and no
// button, because the bridge announces its own address -- an input invites typing something the
// machine already knows, which is how the address came to be maintained by hand at all.
const SR = ctx.sourceRow, BI = ctx.bridgeIcon;
assert(typeof SR === "function" && typeof BI === "function", "sourceRow/bridgeIcon not defined");

// Four detection states, and three of them look alike from a distance.
assert(/busy/.test(BI(1, null)), "nothing known yet must read as in-progress, not as failure");
assert(/busy/.test(BI(1, {status: "detecting"})), "detecting state");

let icon = BI(1, {status: "failed", iface: "mgbe0_0"});
assert(/bad/.test(icon) && /No bridge answered/.test(icon), "failed state: " + icon);
assert(/mgbe0_0/.test(icon), "name the interface it listened on");

icon = BI(1, {status: "ok", ip: "203.0.113.2", mac: "00:00:5e:00:53:01", board: "hololink-lite",
              serial: "abc", sensor_number: 0, serving: true, rate: 2.0});
assert(/srcstate ok/.test(icon), "serving state: " + icon);
assert(/FPGA clock synced to host before each cold start/.test(icon) &&
       /tens to hundreds of ppm/.test(icon), "summarize the PTP evidence and residual drift");

icon = BI(1, {status: "ok", ip: "203.0.113.2", sensor_number: 0, serving: false});
assert(/warn/.test(icon), "found but not the clock source is a WARNING, not a plain success");
assert(/not synchronized to this host/.test(icon), "state the failed PTP relationship concisely");

icon = BI(1, {status: "ok", ip: "203.0.113.2", sensor_number: 0, serving: null, ptp4l: "inactive"});
assert(/srcstate ok/.test(icon), "a failed pmc is not a failed detection");
assert(/PTP state unavailable/.test(icon), "our probe failing must not implicate the bridge");
icon = BI(1, {status: "ok", ip: "203.0.113.2", sensor_number: `0\" onmouseover=\"steal()`,
              board: `<img src=x onerror=steal()>`, serving: true, rate: 1});
assert(!/onmouseover="steal/.test(icon) && !/<img/.test(icon),
       "bridge metadata must not escape the tooltip attribute: " + icon);
assert(!/steal|onerror/.test(icon),
       "short PTP tooltips must omit unneeded and potentially hostile bridge metadata");
console.log("ok  the detection glyph separates busy / found / found-but-not-clock / none");

// The row itself carries no text input and no Detect button -- that is the whole design.
setName(1, "Fixture");
vm.runInContext(`last[1].profile = {name:"Fixture", source:"roce", hsb_ip:"203.0.113.2", ` +
                `expander:0}; last[1].bridge = {status:"ok", ip:"203.0.113.2", serving:true, ` +
                `rate:2, sensor_number:0}`, ctx);
let rowHtml = SR(1);
assert(!/<input/.test(rowHtml), "no input on the row: the address is announced, not typed");
assert(!/>Detect</.test(rowHtml), "no Detect button: detection is automatic");
assert(/srcstate/.test(rowHtml) && /gearbtn/.test(rowHtml), "state glyph + gear: " + rowHtml);
assert(/data-tip="Configure more input options\."/.test(rowHtml),
       "the HSB gear tooltip must stay short");
assert(/>HSB</.test(rowHtml), "the HSB option is labelled simply 'HSB'");
console.log("ok  the Source row is a readout, not a form");

// ALL THREE front-ends carry a text readout, not just the synthetic one. A glyph alone reports
// that DETECTION is happy and says nothing about what it settled on -- and what it settled on is
// the thing the row is asked about.
vm.runInContext(`ui[1] = {desired: {transport: "auto"}, applied: {}, sections: {}}`, ctx);
assert(/203\.0\.113\.2/.test(rowHtml), "HSB names the bridge address: " + rowHtml);
rowHtml = SR(1);
assert(/camera 0/.test(rowHtml), "HSB names the camera port");
assert(/auto/.test(rowHtml), "HSB names the transport it will use");
// `auto` resolves ON THE DEVICE, so it must not be shown as a resolved value while offline -- but
// once the app is running, the receiver that actually won can be named alongside it.
vm.runInContext(`last[1].source = "linux"`, ctx);
assert(/auto → UDP sockets/.test(SR(1)),
       "a running host shows what auto resolved to: " + SR(1));
vm.runInContext(`last[1].source = ""`, ctx);
// Scoped to the READOUT: an unscoped arrow also matches "photon→memory" in the glyph's
// tooltip, which is a different sentence entirely.
assert(!/auto →/.test(SR(1)), "offline, auto must not claim a resolution: " + SR(1));

vm.runInContext(`last[1].profile = {name:"Fixture", source:"v4l2", ` +
                `video:{device:"/dev/video2", format:"MJPG", width:1920, height:1080, fps:30}}; ` +
                `ui[1].desired = {video_format:"YUYV", video_width:640, video_height:480, video_fps:5}`,
                ctx);
const usbRow = SR(1);
assert(/\/dev\/video2/.test(usbRow), "USB names the capture device: " + usbRow);
assert(/YUYV/.test(usbRow) && /640×480/.test(usbRow) && /5 fps/.test(usbRow),
       "USB shows the STAGED mode, previewing the next Run: " + usbRow);
assert(!/MJPG/.test(usbRow), "...not the saved one it is about to replace");
// Put the fixture back the way the next block expects to find it. These tests share one `last`,
// so a block that re-cables a host has to un-re-cable it -- otherwise the next assertion fails
// somewhere unrelated and reads like a bug in the thing it was actually testing.
vm.runInContext(`last[1].profile = {name:"Fixture", source:"roce", hsb_ip:"203.0.113.2", ` +
                `expander:0}`, ctx);
console.log("ok  HSB and USB carry a readout too, and it previews the staged settings");

// A re-cable is announced on the row, unasked -- the whole reason detection is automatic.
vm.runInContext(`last[1].bridge = {status:"ok", ip:"203.0.113.9", serving:true, rate:2, ` +
                `sensor_number:1, moved:true, previous_ip:"203.0.113.2"}`, ctx);
assert(/CABLE MOVED/.test(SR(1)), "a moved cable must announce itself without being asked");
console.log("ok  a moved cable is announced on the row");

// A webcam host gets the SAME shape -- glyph and gear -- because it has the same two questions:
// which /dev/videoN captures, and does this camera do the configured mode.
const CI = ctx.cameraIcon;
vm.runInContext(`last[1].profile = {name:"Fixture", source:"v4l2", ` +
  `video:{device:"/dev/video0", width:1920, height:1080, format:"MJPG", fps:30}}; ` +
  `last[1].bridge = null; last[1].camera = {status:"ok", device:"/dev/video0", ` +
  `card:"HD Webcam C615", nodes:[{device:"/dev/video0",name:"HD Webcam C615"},` +
  `{device:"/dev/video1",name:"HD Webcam C615"}], supported:true, modes:[]}`, ctx);
rowHtml = SR(1);
assert(/USB camera/.test(rowHtml), "the row must represent a webcam host");
assert(/srcstate/.test(rowHtml) && /openCamCfg/.test(rowHtml),
       "a webcam host gets its own glyph and gear: " + rowHtml);
assert(/HD Webcam C615 device on \/dev\/video0; nodes present: \/dev\/video0, \/dev\/video1\./
         .test(rowHtml) && /data-tip="Configure more input options\."/.test(rowHtml),
       "the USB status and gear tooltips must stay concise: " + rowHtml);
assert(!/HSB/.test(rowHtml.split("</select>")[1] || ""),
       "and nothing about a bridge after the dropdown");
console.log("ok  a webcam host gets a camera glyph, not a bridge one");

// The synthetic front-end: nothing is plugged in, so there is nothing to DETECT -- it gets a
// readout of what it will generate, and a gear for the two dials that decide it.
vm.runInContext(`last[1].profile = {name:"Fixture", source:"sim", ` +
  `sim:{transport:"udp", width:1920, height:1093, bytes:8394240, fps:60}}; ` +
  `last[1].bridge = null; last[1].camera = null`, ctx);
rowHtml = SR(1);
assert(/>Simulated</.test(rowHtml), "the dropdown must offer the synthetic front-end");
assert(/1920×1093/.test(rowHtml) && /8\.0 MB/.test(rowHtml),
       "the row states what it will generate: " + rowHtml);
assert(/UDP loopback/.test(rowHtml), "...and over which transport");
assert(/openSimCfg/.test(rowHtml), "with its own config panel, not the bridge's");
assert(!/Detect/.test(rowHtml), "nothing to detect: there is no hardware to ask");
assert(/Frames are simulated on this device without a sensor/.test(rowHtml) &&
       /no cross-clock drift/.test(rowHtml) &&
       /Configure more input options/.test(rowHtml),
       "state the concise synthetic clock contract and configuration action");
mkEl("srccfg");
vm.runInContext(`ui[1].desired.sim_transport = "udp"; ui[1].desired.sim_chunk = 0`, ctx);
ctx.openSimCfg(1);
assert(/whole frame request — UDP splits/.test(els["srccfg"].innerHTML) &&
       /65467/.test(els["srccfg"].innerHTML),
       "UDP chunk choices must state that whole frames are split at the safe payload ceiling");
console.log("ok  the synthetic front-end shows what it generates, with no detection");

// The mode check is the one that hides a 6x frame-rate cliff, so it must be a WARNING, not a tick.
let ci = CI(1, {status: "ok", device: "/dev/video0", card: "HD Webcam C615",
                nodes: [{device: "/dev/video0", name: "HD Webcam C615"}],
                supported: false, modes: [{fourcc: "MJPG", width: 1920, height: 1080, fps: 30}]});
assert(/warn/.test(ci), "an unsupported capture mode must warn: " + ci);
assert(/MJPG 1920x1080@30/.test(ci), "name the best mode the camera does offer");
assert(/slowest stage/.test(ci), "say why it matters -- it does not fail loudly");

ci = CI(1, {status: "failed"});
assert(/bad/.test(ci) && /No capture device/.test(ci), "no camera at all: " + ci);

ci = CI(1, {status: "ok", device: "/dev/video0", supported: null,
            nodes: [{device: "/dev/video0", name: "c"}], modes: []});
assert(/srcstate ok/.test(ci) && /Mode support was not checked/.test(ci),
       "an unaskable question is not a failure of the camera: " + ci);
console.log("ok  the camera glyph separates supported / unsupported-mode / none / unaskable");

// --- 8. the Settings drawer ---------------------------------------------------------------------
// Nothing covered renderSettings, and a rebase resolution quietly stripped its `return` and card
// markup -- leaving an orphan string expression that is VALID JavaScript, so the function returned
// undefined for every host and the drawer read "No devices yet." on a four-device bench. Every
// other suite stayed green. This is the cheap check that would have caught it.
const RS = ctx.renderSettings;
assert(typeof RS === "function", "renderSettings not defined");
mkEl("host-rows");
mkEl("add-family");
vm.runInContext(`last[1] = {profile: {name: "T7000", device_family: "IGX Thor T7000", ` +
                `address: "10.0.0.7"}}`, ctx);
RS();
const drawer = els["host-rows"].innerHTML;
assert(!/No devices yet/.test(drawer), "a registered device must not read as none: " + drawer);
assert(/hostcard/.test(drawer) && /T7000/.test(drawer) && /10\.0\.0\.7/.test(drawer),
       "the card must carry type, address and name: " + drawer);
assert(/hsave/.test(drawer) && /hdel/.test(drawer), "Rename and Remove must be there");
assert(!/hsrc|hsimtr/.test(drawer),
       "cabling is NOT edited here -- it lives on the Hosts page beside the detection");
console.log("ok  the Settings drawer lists registered devices");

// --- 8. the staged ingest settings must reach BOTH the launcher and the dirty check ---------------
//
// Two bugs, one root: the dials were staged into `desired` but ctl() never put them in the
// /control body, and isDirty() never compared them. So changing a transport and pressing Run
// launched the REGISTRY's transport while the panel showed the staged one, and changing it
// mid-run produced no "pending changes" warning. The benchmark path was correct throughout --
// registerExperiment captured them -- which is exactly why nothing caught it.
//
// Registering, launching and dirty-checking have to agree on this key set, so pin all three.
const DIALS = {
  source: "sim",
  transport: "sockets", sim_transport: "udp", sim_width: 1280, sim_height: 720,
  video_format: "YUYV", video_width: 640, video_height: 480, video_fps: 5,
};
let sent = null;
ctx.fetch = (url, opt) => {
  if (url === "/control") sent = JSON.parse(opt.body);
  return Promise.resolve({ok: true, status: 200, json: () => Promise.resolve({})});
};
ctx.ctl(1, "start", Object.assign({load: false, kernel: "roi"}, DIALS));
assert(sent, "ctl did not POST to /control");
for (const [k, v] of Object.entries(DIALS)) {
  assert.strictEqual(sent[k], v, `ctl() must send the staged '${k}' -- the launcher reads body ` +
    `first and registry second, so an absent key silently means "use the registry"`);
}
console.log("ok  pressing Run carries the staged ingest settings, not the registry's");

// Evaluated inside the context rather than read off it: a top-level `const` lives in the script's
// lexical scope, not on globalThis, so ctx.DIRTY_KEYS is undefined even though isDirty sees it.
const D = vm.runInContext("DIRTY_KEYS", ctx);
assert(Array.isArray(D), "DIRTY_KEYS not defined");
for (const k of Object.keys(DIALS)) {
  assert(D.includes(k), `'${k}' is staged and launchable but not in DIRTY_KEYS: changing it ` +
    `mid-run would leave the pane claiming nothing needs restarting`);
  const base = {load: false, source: "sim", ...DIALS};
  assert(ctx.isDirty({desired: {...base, [k]: "CHANGED"}, applied: base}),
         `isDirty missed a change to '${k}'`);
}
assert(!ctx.isDirty({desired: {load: false, ...DIALS}, applied: {load: false, ...DIALS}}),
       "an unchanged config must not read as dirty");
console.log("ok  source and every ingest setting mark the pane as having pending changes");

// The Configuration column names the ingest path, and names ONLY the captured source's own
// settings. A synthetic host's config also carries video_* (staged defaults it will never use),
// so a row that printed everything present would describe a webcam that was not involved.
const D2 = ctx.describeCfg;
assert(/sim udp 1280×720/.test(D2({source: "sim", sim_transport: "udp", sim_width: 1280,
                                   sim_height: 720, video_format: "YUYV", kernel: "roi"})),
       "a synthetic row must name its transport and geometry: " + D2({source: "sim"}));
assert(!/YUYV/.test(D2({source: "sim", sim_transport: "udp", video_format: "YUYV",
                        kernel: "roi"})), "and must not name the webcam settings it ignores");
assert(/hsb sockets/.test(D2({source: "roce", transport: "sockets", kernel: "roi"})),
       "a bridge row must name its transport");
// `auto` is printed too, unlike most defaults. Transport is the axis this column exists to show,
// and it is not really a value: it resolves on the DEVICE to roce or sockets depending on whether
// an RDMA device is present, so two `auto` rows on different machines can be two different
// transports. Hiding it also made a row that chose auto indistinguishable from one registered
// before the setting existed.
assert(/hsb auto/.test(D2({source: "roce", transport: "auto", kernel: "roi"})),
       "auto must be named, not hidden -- it is a resolution rule, not a stable value");
assert(/usb YUYV 640×480@5/.test(D2({source: "v4l2", video_format: "YUYV", video_width: 640,
                                     video_height: 480, video_fps: 5, kernel: "roi"})),
       "a webcam row must name its capture mode");
assert(/nbody 32k/.test(D2({kernel: "nbody", bodies: 32768})),
       "a point registered before source was captured must still summarise");
console.log("ok  the Configuration column names the ingest path it will actually measure");

// Configuration is the SECOND column, right after the device: it is what the row IS, while the
// label is a name someone chose and can be blank or stale.
R({1: {bench: {queue: [q(1, "x", 1)], results: [], run: null}}});
// Scoped to the REGISTERED table. The page draws a results table too, and matching every <th> on
// it would make this assert about whichever happened to render first.
const regHead = body.innerHTML.split(`class="res regtable"`)[1].split("</thead>")[0];
// `<th(?:\s...)?>` and not `<th[^>]*>`: the loose version also matches `<thead>` (as "<th" +
// "ead" + ">"), which quietly prepended an empty column to every result.
const heads = [...regHead.matchAll(/<th(?:\s[^>]*)?>([^<]*)</g)].map(m => m[1].trim());
// heads[0] is the selection column, whose header is the Select All BUTTON rather than a word.
assert(/<th class="selcol"><button class="selall"/.test(regHead),
  "the selection column's header is the Select All button: " + regHead.slice(0, 200));
assert.deepStrictEqual(heads.slice(1, 7),
  ["Label", "Registered", "Device Name", "Configuration", "Repeats", "Samples"],
  "column order changed: " + JSON.stringify(heads));
// A stray "<" or ">" inside a title attribute truncates it in the browser and is why this
// assertion once read a header as "-": the tooltip said "<device>-<n>" and the markup ended early.
assert(!/<th title="[^"]*[<>]/.test(regHead), "no raw angle brackets inside a title attribute");
assert(/th class="cfgcol"/.test(body.innerHTML) && /td class="[^"]*cfgcol/.test(body.innerHTML),
  "both the header and the cell need cfgcol -- table.res right-aligns all but :first-child, so " +
  "left alignment has to be said for each");
console.log("ok  Configuration sits second and is tagged for left alignment");

// The Configuration column is now the ONLY description of a point, so it has to carry every
// setting -- and the knobs by the names printed on the buttons that set them, not "K1,K2". Those
// strings get read aloud and pasted into reports, where "K1+K2" means nothing without our spec.
const full = D2({
  source: "roce", transport: "sockets", kernel: "nbody", bodies: 32768, load: true,
  ai_model: "DA3-BASE", ai_size: 504, rtos: true, pin: true, greenctx: true, critical_sms: 47,
  distributed: true, mps: true, show_camera: true, show_depth: true,
});
for (const want of ["hsb sockets", "nbody 32k", "BASE@504", "RT Scheduler", "Pinned Cores",
                    "Green Context 47 SM", "distributed", "MPS", "camera + depth view"]) {
  assert(full.includes(want), `Configuration is missing "${want}": ${full}`);
}
assert(!/\bK1\b|\bK2\b|\bK3\b/.test(full), "knobs must be spelled out, never K1/K2/K3: " + full);
// Both halves of the AI comparison are stated. A blank where "no AI" belongs reads as unknown,
// and off-vs-on is the comparison this lab exists to make.
assert(/no AI/.test(D2({kernel: "roi"})), "AI off must be named, not left blank");
assert(/no knobs/.test(D2({kernel: "roi"})), "knobs off must be named too");
// Topology and viewers are named only when ON -- they are off in nearly every row, and trailing
// "· single process · no MPS · no viewers" on all of them buries what actually differs.
assert(!/distributed|MPS|view/.test(D2({kernel: "roi"})), "off-by-default extras stay quiet");
console.log("ok  Configuration carries every setting, with knobs spelled out");

const agentCfg = D2({source: "sim", sim_transport: "tcp", sim_width: 1920, sim_height: 1080,
                     sim_bytes: 8294400, sim_fps: 60, sim_chunk: 4096,
                     kernel: "roi", load: false, show_depth: true,
                     ai_model: "DA3-BASE", ai_size: 714, knobs: "k3", critical_sms: 47});
for (const want of ["sim tcp 1920×1080@60", "payload 8294400 B", "chunk 4096 B",
                    "BASE@714", "Green Context 47 SM"]) {
  assert(agentCfg.includes(want), `canonical agent config is missing ${want}: ${agentCfg}`);
}
assert(!agentCfg.includes("no AI") && !agentCfg.includes("no knobs"),
       "canonical knobs/show_depth must win over absent browser aliases: " + agentCfg);
const gain2 = D2({source: "roce", transport: "sockets", hsb_digital_gain: 2,
                  exposure: 200, analog_gain: 12, kernel: "roi", knobs: ""});
const gain4 = D2({source: "roce", transport: "sockets", hsb_digital_gain: 4,
                  exposure: 200, analog_gain: 12, kernel: "roi", knobs: ""});
assert(gain2 !== gain4 && /digital gain 2/.test(gain2) && /exposure 200/.test(gain2),
       "material HSB axes must distinguish otherwise-identical rows");
console.log("ok  agent-form knobs, AI intent, payload/chunk/FPS, and HSB controls are visible");

const effectiveAuto = ctx.resultDescriptionConfig({
  config: {application_id: "critical-path", source: "roce", transport: "auto", kernel: "roi",
           knobs: "", load: false},
  effective_config: {application_id: "critical-path", topology: "single",
                     effective_source: "hsb", transport: "sockets", kernel: "roi", bodies: 0,
                     load: false, show_camera: false, show_depth: false, knobs_effective: 0,
                     cuda_mps_active: false, critical_sms: 0, digital_gain: 4,
                     exposure: -1, analog_gain: -1},
});
assert(/hsb sockets/.test(D2(effectiveAuto)) && !/hsb auto/.test(D2(effectiveAuto)),
       "measured rows must show resolved effective transport, not the requested auto token");
console.log("ok  result descriptions use verified effective axes");

// --- 9. a source panel is a FORM: Save applies, Close discards ---------------------------------
//
// The settings inside stage into `desired` the moment a dropdown moves, which is what lights the
// Restart button and what a registered experiment captures. But that meant opening HSB Config,
// changing Transport and closing WITHOUT saving left the change in force -- next to a Save button
// that visibly did nothing for that control. The obvious reading ("nothing counts until I press
// Save") was wrong, and nothing on screen said so.
vm.runInContext(`
  ui[1] = {desired: {transport: "auto", sim_transport: "memory", sim_width: 1920,
                     sim_height: 1080, sim_fps: 60, sim_chunk: 8192},
           applied: {}, sections: {}};
  panes[1] = panes[1] || {};
  last[1] = last[1] || {profile: {name: "T7000", source: "roce"}};
`, ctx);
const desired1 = () => vm.runInContext("ui[1].desired", ctx);

ctx.srcCfgBegin(1, "hsb");
desired1().transport = "sockets";           // as setIngest() would
ctx.closeSourceCfg();
assert.strictEqual(desired1().transport, "auto",
  "closing without Save must put the staged transport back");

ctx.srcCfgBegin(1, "hsb");
desired1().transport = "sockets";
ctx.srcCfgCommit();                          // as any Save does
ctx.closeSourceCfg();
assert.strictEqual(desired1().transport, "sockets",
  "a saved change must survive Close");

// Close with nothing open, or twice, must not throw or revert something else.
ctx.closeSourceCfg();
assert.strictEqual(desired1().transport, "sockets", "a second Close must be a no-op");

// Each panel reverts only ITS OWN keys -- backing out of the sim panel must not touch the
// bridge's transport, which the user may have set deliberately beforehand.
ctx.srcCfgBegin(1, "sim");
desired1().sim_transport = "udp";
desired1().sim_fps = 30;
desired1().transport = "coe";
ctx.closeSourceCfg();
assert.strictEqual(desired1().sim_transport, "memory", "the sim panel reverts its own keys");
assert.strictEqual(desired1().sim_fps, 60,
  "closing without Save must restore the simulated FPS");
assert.strictEqual(desired1().transport, "coe",
  "...and leaves keys it does not own alone: " + JSON.stringify(desired1()));

// Synthetic FPS is a first-class setting, displayed as a bounded numeric input and persisted by
// the same Save gesture as transport and geometry. The button label must not change terminology
// after the first edit.
ctx.openSimCfg(1);
assert(/aria-label="Simulated source frames per second"/.test(ctx.document.getElementById("srccfg").innerHTML),
  "the simulated source panel must expose an FPS input");
assert(!/>Chunk<\/i><select/.test(ctx.document.getElementById("srccfg").innerHTML),
  "memory transport must not show a meaningless Chunk control");
ctx.setSimTransport(1, "udp");
assert.strictEqual(desired1().sim_transport, "udp",
  "changing simulated transport must stage the selected value");
assert(/>Chunk<\/i><select/.test(ctx.document.getElementById("srccfg").innerHTML),
  "selecting UDP must reveal Chunk immediately without closing the panel");
ctx.setSimTransport(1, "tcp");
assert(/>Chunk<\/i><select/.test(ctx.document.getElementById("srccfg").innerHTML) &&
       /whole frame — one write/.test(ctx.document.getElementById("srccfg").innerHTML),
  "selecting TCP must keep Chunk visible and redraw its transport-specific option");
ctx.setSimTransport(1, "memory");
assert(!/>Chunk<\/i><select/.test(ctx.document.getElementById("srccfg").innerHTML),
  "returning to memory must hide Chunk immediately");
ctx.setSimTransport(1, "udp");
ctx.closeSourceCfg();
assert.strictEqual(desired1().sim_transport, "memory",
  "redrawing for a transport change must preserve the original Close rollback point");
ctx.openSimCfg(1);
assert(/min="1" max="1000" step="any"/.test(ctx.document.getElementById("srccfg").innerHTML),
  "the simulated FPS input must show the backend's bounds");
assert(/>Save<\/button>/.test(ctx.document.getElementById("srccfg").innerHTML)
       && !/Save as default/.test(ctx.document.getElementById("srccfg").innerHTML),
  "the simulated source action must always be labelled Save");
const simFpsInput = {value: "30"};
ctx.setSimFps(1, simFpsInput);
assert.strictEqual(desired1().sim_fps, 30,
  "typing 30 FPS must stage the exact value for the next run and experiment");
assert.strictEqual(ctx.document.getElementById("cfg-save").textContent, "Save",
  "editing FPS must retain the same Save label");
ctx.srcCfgCommit();
ctx.closeSourceCfg();
assert.strictEqual(desired1().sim_fps, 30, "saved simulated FPS must survive Close");
simFpsInput.value = "2000";
ctx.setSimFps(1, simFpsInput);
assert.strictEqual(desired1().sim_fps, 1000,
  "the simulated FPS control must clamp to the backend's maximum");
assert.strictEqual(simFpsInput.value, "1000", "the visible FPS must show the clamped value");
console.log("ok  a source panel discards on Close and applies on Save");

// --- 10. re-running adds rows, and the table SAYS which attempt each one is -------------------
//
// Re-running never overwrites: a measured row is a record, and the usual reason to re-run is
// doubt about the number you would be destroying. But two rows for the same repeat, same label,
// same configuration, different numbers, and nothing explaining why is just as bad -- so the
// second and later attempts are marked. Counted at render time from the list, not stored, because
// deleting an earlier result really does make the next one the first attempt.
const again = (rep, p50) => ({
  host_id: 1, experiment_id: 77, label: "twice", repeat: rep, repeats: 2,
  at: "2026-08-03 10:00:00", samples_target: 2000, short: false, aborted: null,
  clocks: {locked: true}, gaps: 0, deadline_miss_pct: 0, budget_ms: 16.67,
  config: {kernel: "roi"},
  spans: {host_path: {n: 2000, p50, p99: p50 + 1, std: 0.1,
                      max: p50 + 2, min: p50 - 0.1}},
});
ctx.setExpStat("p50");   // an earlier block leaves the selector on p99
R({1: {bench: {queue: [], results: [again(1, 1.0), again(2, 1.1)], run: null}}});
assert(!/class="attempt"/.test(body.innerHTML),
       "a single pass through the repeats must not be marked at all");
R({1: {bench: {queue: [],
               results: [again(1, 1.0), again(2, 1.1), again(1, 2.0), again(2, 2.1)],
               run: null}}});
const marks = body.innerHTML.match(/class="attempt">·(\d+)/g) || [];
assert.deepStrictEqual(marks.length, 2,
  "exactly the two SECOND attempts are marked: " + JSON.stringify(marks));
assert(marks.every(m => m.endsWith("2")), "and they are marked as attempt 2: " + marks);
assert(/2\.00/.test(body.innerHTML) && /1\.00/.test(body.innerHTML),
       "both attempts' numbers survive -- re-running must not overwrite");
console.log("ok  a re-run adds marked rows instead of overwriting the old ones");

// A RE-RUN GETS ITS ROW IMMEDIATELY, not when the number lands. The pending-row loop generates
// `done + 1 .. repeats`, which is empty for a point already measured its full number of times --
// so pressing Start on a finished point showed nothing until the result arrived minutes later.
// The table looked like the button had done nothing, which is exactly when a person presses it
// again.
R({1: {bench: {queue: [{id: 77, label: "twice", seq: 1, repeats: 2, samples: 2000,
                        config: {kernel: "roi"}}],
               results: [again(1, 1.0), again(2, 1.1)],
               run: {active: true, host_id: 1, total: 2, index: 0, point: "twice",
                     repeat: 1, phase: "capturing", captured: 40, target: 2000, message: ""}}}});
h = body.innerHTML;
assert(/class="capturing">capturing…/.test(h),
       "a re-run must show a capturing row at once: " + h.slice(-700));
assert(/class="attempt">·2/.test(h),
       "...marked as the SECOND attempt at that repeat, not a duplicate: " + h.slice(-700));
console.log("ok  re-running a finished point shows its row immediately");

// The Measured column carries the recorded stamp, and says so in the same vocabulary as the
// span cells when there is nothing to show.
assert(/<th[^>]*>Measured<\/th>/.test(h), "the Measured column must exist: " + h.slice(0, 900));
assert(/2026-08-03 10:00:00/.test(h), "a measured row shows when it was captured");
console.log("ok  the Measured column shows the recorded capture time");

// abs jitter is max - min, derived rather than stored.
ctx.setExpStat("jitter");
R({1: {bench: {queue: [], results: [again(1, 5.0)], run: null}}});
assert(/2\.10/.test(body.innerHTML),
       "abs jitter = max - min = 7.0 - 4.9: " + body.innerHTML.slice(-400));
ctx.setExpStat("p50");
console.log("ok  abs jitter is computed from both ends of the distribution");

// --- 11. Home: the setup card is ALWAYS there -------------------------------------------------
// It used to be one branch of the "what next" card, so it disappeared the moment every registered
// machine was ready -- which is exactly the state you are in when you go to add the next one.
const HB = mkEl("home-body");
const RH = ctx.renderHome;
RH({});                                                   // empty lab
assert(/Set Up New Host Device/.test(HB.innerHTML), "empty lab must offer setup");
assert(/No devices registered yet/.test(HB.innerHTML), "...and say the lab is empty");

HB.dataset.key = "";
RH({1: {profile: {name: "A", setup_complete: false, device_family: "IGX Thor T7000"}}});
assert(/Set Up New Host Device/.test(HB.innerHTML), "a pending device must offer setup");
assert(/registered but not yet built/.test(HB.innerHTML), "...and name the pending count");

HB.dataset.key = "";
RH({1: {profile: {name: "A", setup_complete: true, device_family: "IGX Thor T7000"}}});
assert(/Set Up New Host Device/.test(HB.innerHTML),
       "a FULLY READY lab must still offer setup -- that is when you add the next machine: "
       + HB.innerHTML.slice(-300));
assert(!/Go to <b>Hosts<\/b> to configure/.test(HB.innerHTML),
       "the redundant all-ready instruction panel must stay removed");
console.log("ok  Home always offers setup without a redundant all-ready panel");

// --- 12. nothing optional touches a device while it is being measured -------------------------
//
// There is no auto-refresh any more -- a periodic read is a periodic disturbance whether or not
// anyone is looking. What remains is one button, and it is refused while the driver is capturing.
// The SERVER refuses too (see _serve_logs); this is the half that explains rather than enforces.
const logPre = mkEl("logpre-1");
mkEl("logwhen-1");
vm.runInContext(`last[1] = last[1] || {};
  last[1].last_launch_command = "SOURCE=sim CRITICAL_SMS=32 LOAD_SMS=16 bash /lab/run_app.sh start";
  last[1].bench = {run: null}`, ctx);
ctx.onLogsToggle(1, true);
assert(/Device command:\nSOURCE=sim CRITICAL_SMS=32 LOAD_SMS=16/.test(logPre.textContent) &&
       /press Load log/.test(logPre.textContent),
       "opening Logs must show the exact launch command before any device read: " +
       logPre.textContent);
assert(ctx.benchRunning() === false, "no run -> not running");
assert(typeof ctx.setLogAuto === "undefined",
       "the auto-refresh timer is gone, not merely disabled");
assert(typeof ctx.downloadFullLog === "function" && /Download full log/.test(src),
       "Logs must offer an explicit complete-file download after a live run stops");

vm.runInContext(`last[1].bench = {run: {active: true, host_id: 1}}`, ctx);
assert(ctx.benchRunning() === true, "an active run must be visible lab-wide");
logPre.textContent = "";
ctx.fetchLogs(1);
assert(/benchmark is capturing/.test(logPre.textContent),
       "loading the log during a capture must refuse and say why: " + logPre.textContent);

// A run on ANOTHER device counts: the driver measures one machine at a time, but the run belongs
// to the lab and only the machine being measured carries `run` in its snapshot.
vm.runInContext(`last[1].bench = {run: null}; last[2] = {bench: {run: {active: true, host_id: 2}}}`, ctx);
assert(ctx.benchRunning() === true, "a run on another host still counts");
vm.runInContext(`delete last[2]`, ctx);
console.log("ok  the log is a manual pull, refused while a benchmark is capturing");

// --- 13. app-aware live metric tabs -------------------------------------------------------------
// Adding a custom metric must not add a seventh empty column to reference benchmark results, but
// that same descriptor must produce a real custom live row. Most importantly, a single global tab
// key cannot leave Critical Host Path selected on a custom app, or Example selected on a reference
// host. Each pane remembers a compatible selection per application; a click propagates only to
// other panes whose observed applications declare that metric.
const liveMetricIds = vm.runInContext(`MEASURES.map(metric => metric.metricId)`, ctx);
const benchmarkMetricIds = vm.runInContext(`BENCHMARK_MEASURES.map(metric => metric.metricId)`, ctx);
assert(liveMetricIds.includes("example_source_to_sink"),
       "the canonical custom metric must be part of the live descriptor set");
assert.deepStrictEqual(Array.from(benchmarkMetricIds), [
  "photon_to_memory", "critical_host_path", "frame_prep_gpu", "ai_workload",
], "the reference result table must retain exactly its four primary metrics");

// Prior focused tests used intentionally lightweight pane stubs. Start this integration scenario
// with four complete panes so setMeasure/setActive exercise their real cross-pane loops.
vm.runInContext(`
  for (const id of Object.keys(panes)) delete panes[id];
  for (const id of Object.keys(tabs)) delete tabs[id];
  for (const id of Object.keys(last)) delete last[id];
  activeHost = null;
  _metricAuditPane = function (hostId, snapshot) {
    const el = document.getElementById("audit-pane-" + hostId);
    el.querySelector = selector => document.getElementById(selector.slice(1));
    const plots = {}, hists = {};
    for (const metric of MEASURES) {
      plots[metric.key] = {
        height: 220, data: null,
        setData(value) { this.data = value; }, setSize() {}, setScale() {},
      };
      hists[metric.key] = document.getElementById("hist-" + metric.key + "-" + hostId);
    }
    panes[hostId] = {el, plots, hists};
    tabs[hostId] = document.getElementById("audit-tab-" + hostId);
    last[hostId] = snapshot;
  };
  _metricAuditCustom = {
    application_id: "host-span-holoscan-example", runner_adapter: "host-span-artifact",
    manifest_status: "verified", manifest_error: "", artifact_finalized: true,
    host_span_qualification: {status: "experimental", reason: "adapter fixture",
      valid_records: 3, invalid_records: 0, dropped_records: 0},
    host_span_dropped_records: 0, invalid_records: 0, run_id: "run_92_metric_audit",
    effective_config: {effective_source: "synthetic", expected_samples: 3,
      sample_start: 0, record_count: 3},
    stats_example_source_sink: {p50: 1.2, mean: 1.3, p99: 1.5, max: 1.5, std: 0.1, n: 3},
    chart_example_source_sink: [1.2, 1.3, 1.5],
  };
  _metricAuditReference = {
    application_id: "critical-path", runner_adapter: "systemd-container",
    transport_available: false, readout_available: true, ai_available: true,
  };
  _metricAuditPane(92, _metricAuditCustom);
  _metricAuditPane(94, _metricAuditReference);
  _metricAuditPane(95, Object.assign({}, _metricAuditReference, {transport_available: true}));
`, ctx);

const customSnapshot = vm.runInContext(`_metricAuditCustom`, ctx);
const referenceSnapshot = vm.runInContext(`_metricAuditReference`, ctx);
ctx.renderMeasureTabs(92, ctx.measureAvailability(customSnapshot));
ctx.renderMeasureTabs(94, ctx.measureAvailability(referenceSnapshot));
ctx.renderMeasureTabs(95, ctx.measureAvailability(
  vm.runInContext(`last[95]`, ctx)));

let customTabs = els["mtabs-92"].innerHTML;
let referenceTabs = els["mtabs-94"].innerHTML;
assert((customTabs.match(/<button class="mtab/g) || []).length === 1 &&
       /class="mtab on"[^>]*onclick="setMeasure\(92,'ex'\)"/.test(customTabs) &&
       /Example Source → Sink/.test(customTabs) && !/Critical Path/.test(customTabs),
       "custom panes must default to and render only their first declared metric: " + customTabs);
assert((referenceTabs.match(/<button class="mtab/g) || []).length === 7 &&
       /class="mtab on"[^>]*onclick="setMeasure\(94,'h'\)"/.test(referenceTabs) &&
       /Critical Path/.test(referenceTabs) && !/Example Source → Sink/.test(referenceTabs),
       "reference panes must default to Critical Path and retain seven declared tabs: " +
       referenceTabs);
assert(/class="mtab dim"[^>]*onclick="setMeasure\(94,'t'\)"/.test(referenceTabs),
       "a declared but source-unavailable metric must stay visible and dimmed: " + referenceTabs);
assert(!/lock host-path y-axis/.test(customTabs) && /lock host-path y-axis/.test(referenceTabs),
       "the reference-only y-axis control must follow the declared host-path metric");

// Exercise the same production field lookup and row renderer used by render(): the state_field
// from the metric descriptor must carry both statistics and chart data into the custom row.
vm.runInContext(`
  _metricAuditOriginalDrawHist = drawHist;
  _metricAuditHistogram = null;
  drawHist = function (_canvas, values) { _metricAuditHistogram = Array.from(values); };
  const metric = MEASURES.find(item => item.metricId === "example_source_to_sink");
  fillRow(92, metric.key,
    _metricAuditCustom["stats_" + metric.field],
    _metricAuditCustom["chart_" + metric.field],
    panes[92].plots[metric.key], panes[92].hists[metric.key], metric.color, false);
`, ctx);
const customStatsHtml = els["stats-ex-92"].innerHTML;
const plottedCustom = vm.runInContext(`panes[92].plots.ex.data[1]`, ctx);
const histogramCustom = vm.runInContext(`_metricAuditHistogram`, ctx);
assert(/>1\.2</.test(customStatsHtml) && />1\.5</.test(customStatsHtml) && />3</.test(customStatsHtml),
       "canonical custom statistics must render in their live row: " + customStatsHtml);
assert.deepStrictEqual(Array.from(plottedCustom), [1.2, 1.3, 1.5],
       "canonical custom chart samples must reach the live plot");
assert.deepStrictEqual(Array.from(histogramCustom), [1.2, 1.3, 1.5],
       "canonical custom chart samples must reach the histogram");

// One physical pane can observe a custom artifact, stage/run the reference app, then observe a new
// custom artifact. Its two application selections must remain independent and compatible.
vm.runInContext(`last[92] = Object.assign({}, _metricAuditReference)`, ctx);
ctx.renderMeasureTabs(92, ctx.measureAvailability(referenceSnapshot));
assert(vm.runInContext(`selectedMeasureForHost(92)`, ctx) === "h" &&
       /onclick="setMeasure\(92,'h'\)"/.test(els["mtabs-92"].innerHTML),
       "switching a pane to the reference app must choose Critical Host Path");
vm.runInContext(`last[92] = _metricAuditCustom`, ctx);
ctx.renderMeasureTabs(92, ctx.measureAvailability(customSnapshot));
assert(vm.runInContext(`selectedMeasureForHost(92)`, ctx) === "ex" &&
       /onclick="setMeasure\(92,'ex'\)"/.test(els["mtabs-92"].innerHTML),
       "switching back to the custom app must restore its compatible prior selection");

ctx.setMeasure(94, "p");
assert(vm.runInContext(`selectedMeasureForHost(94)`, ctx) === "p" &&
       vm.runInContext(`selectedMeasureForHost(95)`, ctx) === "p" &&
       vm.runInContext(`selectedMeasureForHost(92)`, ctx) === "ex",
       "a reference metric click must propagate to reference panes only");
ctx.setMeasure(92, "ex");
assert(vm.runInContext(`selectedMeasureForHost(94)`, ctx) === "p" &&
       vm.runInContext(`selectedMeasureForHost(95)`, ctx) === "p",
       "a disjoint custom metric click must not replace reference selections");

ctx.setActive(92);
ctx.setActive(94);
ctx.setActive(92);
customTabs = els["mtabs-92"].innerHTML;
referenceTabs = els["mtabs-94"].innerHTML;
assert(/class="mtab on"[^>]*onclick="setMeasure\(92,'ex'\)"/.test(customTabs) &&
       /class="mtab on"[^>]*onclick="setMeasure\(94,'p'\)"/.test(referenceTabs) &&
       !/Example Source → Sink/.test(referenceTabs),
       "host switches must retain compatible active tabs without showing undeclared metrics");
vm.runInContext(`drawHist = _metricAuditOriginalDrawHist`, ctx);
console.log("ok  custom/reference live metrics are app-aware, rendered and safely synchronized");

console.log("\nall renderExperiments checks passed");

// A lease refusal is coordination, not broken JavaScript. Inline onclick handlers do not await
// promises, so the wrapper itself must resolve after presenting an actionable toast.
(async () => {
  const result = await ctx.runUiAction("Source update failed", () =>
    Promise.reject(new Error(
      "device is reserved by another dashboard or labctl operation; wait for the command")));
  const toasts = els.toasts.children;
  assert.strictEqual(result, null, "a handled UI action must terminate its rejected promise");
  assert(toasts.length && /Device temporarily unavailable/.test(toasts[toasts.length - 1].innerHTML) &&
         /Wait a moment, then try again/.test(toasts[toasts.length - 1].innerHTML),
         "a lease refusal needs an actionable toast instead of the global JS-error banner");
  assert(ctx.isDeviceReservationError(new Error("host controls are locked while a benchmark is active")),
         "benchmark lock refusals must use the same normal coordination path");
  console.log("ok  device lease conflicts resolve into one actionable toast");
})().catch(error => {
  console.error(error);
  process.exitCode = 1;
});
