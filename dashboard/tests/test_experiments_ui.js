// Headless smoke test for renderExperiments(): loads the dashboard's page script into a vm with a
// minimal DOM stub and asserts what the Experiments table produces for empty / queued / measured
// snapshots. No device is touched -- the input is fabricated JSON in the same shape as /stream.
const fs = require("fs"), vm = require("vm"), assert = require("assert");

const path = require("path");
const html = fs.readFileSync(
  process.argv[2] || path.join(__dirname, "..", "web", "index.html"), "utf8");
const src = [...html.matchAll(/<script>([\s\S]*?)<\/script>/g)].map(m => m[1]).join("\n");

const els = {};
function mkEl(id) {
  return els[id] = {id, dataset: {}, innerHTML: "", style: {}, classList: {add(){}, remove(){}, toggle(){}},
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

const ctx = {
  document, window: {addEventListener(){}, location: {hash: ""}, matchMedia: () => ({matches: false})},
  console, JSON, Math, Date, Object, Array, String, Number, isNaN, parseInt, parseFloat,
  setTimeout: () => 0, setInterval: () => 0, clearTimeout(){}, clearInterval(){},
  requestAnimationFrame: () => 0,
  fetch: () => Promise.resolve({json: () => Promise.resolve({})}),
  EventSource: function () { this.addEventListener = () => {}; this.onmessage = null; },
  localStorage: {getItem: () => null, setItem(){}, removeItem(){}},
  confirm: () => true, alert(){}, devicePixelRatio: 1,
  location: {hash: "", href: "http://localhost/"}, history: {replaceState(){}, pushState(){}},
  navigator: {userAgent: "node"}, ResizeObserver: function () { this.observe = () => {}; },
};
ctx.globalThis = ctx;
vm.createContext(ctx);
vm.runInContext(src, ctx, {filename: "index.html"});

const body = els["experiments-body"];
const R = ctx.renderExperiments;
assert(typeof R === "function", "renderExperiments not defined");

// --- 1. nothing registered anywhere -----------------------------------------------------------
R({1: {bench: {queue: [], results: [], run: null}}});
assert(/No registered experiments/.test(body.innerHTML), "empty state missing");
assert(!/<table/.test(body.innerHTML), "empty state should not draw a table");
console.log("ok  empty state");

// --- 2. two hosts with queued points, nothing measured ----------------------------------------
const q = (id, label, repeats) => ({id, label, repeats, samples: 2000, config: {kernel: "roi"}});
const snap2 = {
  1: {bench: {queue: [q(11, "T7000 · baseline", 2)], results: [], run: null}},
  2: {bench: {queue: [q(21, "Mini · baseline", 1)], results: [], run: null}},
};
R(snap2);
let h = body.innerHTML;
assert(/<table class="res"/.test(h), "table missing");
assert(/Start Experiment/.test(h), "start button missing");
assert(!/disabled/.test(h.split("Start Experiment")[0].slice(-120)), "start button wrongly disabled");
// 2 repeats on host 1 + 1 on host 2 = 3 rows
assert.strictEqual((h.match(/<tr class="rrun"|<tr>/g) || []).length, 4, "expected 4 <tr> (1 head + 3 rows)");
assert(/1\/2/.test(h) && /2\/2/.test(h) && /1\/1/.test(h), "repeat counters wrong");
assert((h.match(/queued/g) || []).length >= 3, "rows should read queued");
console.log("ok  queued rows, both hosts, repeats expanded");

// --- 3. one point measured, one running, statistic selector ------------------------------------
const res = {
  host_id: 1, experiment_id: 11, label: "T7000 · baseline", repeat: 1, repeats: 2,
  at: "2026-07-30 09:00:00", samples_target: 2000, short: false, aborted: null,
  clocks: {locked: true}, gaps: 3, deadline_miss_pct: 0.1, budget_ms: 16.67,
  config: {kernel: "roi"},
  spans: {compute: {n: 2000, p50: 1.23, p99: 2.34, std: 0.11, max: 9.9},
          prep: {n: 2000, p50: 0.5, p99: 0.9, std: 0.05, max: 3.0},
          ai: {n: 2000, p50: 12.0, p99: 14.0, std: 0.4, max: 20.0}},
};
const snap3 = {
  1: {bench: {queue: [q(11, "T7000 · baseline", 2)], results: [res],
              run: {active: true, host_id: 1, total: 3, index: 1, point: "T7000 · baseline",
                    repeat: 2, phase: "capturing", captured: 500, target: 2000, message: ""}}},
  2: {bench: {queue: [q(21, "Mini · baseline", 1)], results: [], run: null}},
};
R(snap3);
h = body.innerHTML;
assert(/1\.23/.test(h), "p50 of compute not shown by default");
assert(/n\/a/.test(h), "transport should render n/a when the span is absent");
assert(/class="rrun"/.test(h), "the running point should be highlighted");
assert(/capturing…/.test(h), "running row should show the phase");
assert(/Stop</.test(h) && !/Start Experiment/.test(h), "Stop should replace Start during a run");
assert(!/Clear results/.test(h), "Clear must be hidden during a run");
assert(/dropped: 3 frames/.test(h), "provenance tooltip missing");
console.log("ok  measured + running row, provenance tooltip");

ctx.setExpStat("p99");
R(snap3);
h = body.innerHTML;
assert(/2\.34/.test(h) && !/1\.23/.test(h), "statistic selector did not switch to p99");
assert(/p99 ms/.test(h), "unit row did not follow the selector");
console.log("ok  statistic selector switches every column");

// --- 4. a result whose experiment was unregistered still shows ---------------------------------
R({1: {bench: {queue: [], results: [res], run: null}}});
h = body.innerHTML;
assert(/T7000 · baseline/.test(h), "orphaned result dropped from the table");
assert(!/qdel/.test(h), "orphaned row should have no remove button");
console.log("ok  orphaned results survive an unregister");

// --- 5. the device name is prepended from the registry, at render time -------------------------
// profileOf() reads the same `last` map the rest of the page does.
const setName = (id, name) =>
  vm.runInContext(`last[${id}] = {profile: {name: ${JSON.stringify(name)}}}`, ctx);
setName(1, "Bench T7000");
setName(2, "Mini");
R({1: {bench: {queue: [q(11, "baseline", 1)], results: [], run: null}},
   2: {bench: {queue: [q(21, "baseline", 1)], results: [], run: null}}});
h = body.innerHTML;
assert(/Bench T7000 · baseline/.test(h) && /Mini · baseline/.test(h),
       "device names not prepended: " + h.slice(0, 400));
console.log("ok  each row is labelled with the device that produced it");

// A label with no name in it gets one.
R({1: {bench: {queue: [q(31, "nbody 32k", 1)], results: [], run: null}}});
h = body.innerHTML;
assert(/Bench T7000 · nbody 32k/.test(h), "device name not prepended: " + h.slice(0, 400));
console.log("ok  a bare label gets the device name");

// Renaming the device relabels its rows rather than splitting them across two names.
setName(1, "Renamed Box");
R({1: {bench: {queue: [q(31, "nbody 32k", 1)], results: [], run: null}}});
h = body.innerHTML;
assert(/Renamed Box · nbody 32k/.test(h), "rename did not repaint the table");
console.log("ok  renaming a device relabels its rows");

// An empty label falls back to just the device name rather than a leading separator.
R({1: {bench: {queue: [q(41, "", 1)], results: [], run: null}}});
assert(/Renamed Box<\/td>/.test(body.innerHTML), "empty label should be just the device name");
console.log("ok  an empty label is just the device name");

// --- 6. the clock-drift pill, in the Photon->Memory row header ---------------------------------
const pill = mkEl("driftpill-1"), dnote = mkEl("driftnote-1");
const U = ctx.updateDrift;
assert(typeof U === "function", "updateDrift not defined");

// Webcam host: no bridge timestamp, so nothing to say at all.
U(1, {transport_available: false, clock: {}});
assert(pill.innerHTML === "" && dnote.innerHTML === "", "webcam host should show no drift pill");
console.log("ok  no drift pill on a host with no bridge timestamp");

// Still estimating.
U(1, {transport_available: true, clock: {span_s: 120, needs_s: 600, ready: false}});
assert(/measuring…\s*120\/600/.test(pill.innerHTML), "measuring pill missing: " + pill.innerHTML);
assert(dnote.innerHTML === "", "no consequence to state while still measuring");
console.log("ok  pill reports the estimator warming up");

// Converged and healthy: pill only, no warning.
U(1, {transport_available: true,
      clock: {span_s: 700, ready: true, ppm: 0.01, ms_per_day: 0.9, drift_this_run_ms: 0}});
assert(/CLOCK DRIFT/.test(pill.innerHTML) && !/clkbad/.test(pill.innerHTML),
       "healthy clock should not be flagged: " + pill.innerHTML);
assert(dnote.innerHTML === "", "healthy clock should state no consequence");
console.log("ok  a healthy clock gets a pill and no warning");

// Drifting: pill goes amber AND the row says what it costs.
U(1, {transport_available: true,
      clock: {span_s: 700, ready: true, ppm: 236, ms_per_day: 20390, drift_this_run_ms: 7.8}});
assert(/clkbad/.test(pill.innerHTML), "drifting clock not flagged: " + pill.innerHTML);
assert(/236 ppm/.test(pill.innerHTML), "ppm missing from pill");
assert(/p50 and std are NOT usable here/.test(dnote.innerHTML), "consequence missing");
assert(/7\.8 ms of ramp/.test(dnote.innerHTML), "ramp estimate wrong: " + dnote.innerHTML);
console.log("ok  a drifting clock flags the pill and states the consequence");

// The pill is NOT in the host status strip any more.
assert(typeof ctx.gpuLoadHtml === "function", "gpuLoadHtml not reachable — check the name");
const chips = ctx.gpuLoadHtml({gpus: [], clocks: {}, transport_available: true,
                                           clock: {span_s: 700, ready: true, ppm: 236,
                                          ms_per_day: 20390, drift_this_run_ms: 7.8}});
assert(!/CLOCK DRIFT/.test(chips), "drift pill still in the status strip: " + chips);
console.log("ok  the status strip no longer carries the drift pill");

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
assert(/srcstate ok/.test(icon) && /203\.0\.113\.2/.test(icon), "serving state: " + icon);
assert(/taking its clock from THIS host/.test(icon), "say what serving means");

icon = BI(1, {status: "ok", ip: "203.0.113.2", sensor_number: 0, serving: false});
assert(/warn/.test(icon), "found but not the clock source is a WARNING, not a plain success");
assert(/other port/.test(icon), "and its fix is to move the cable to the bridge's other port");

icon = BI(1, {status: "ok", ip: "203.0.113.2", sensor_number: 0, serving: null, ptp4l: "inactive"});
assert(/srcstate ok/.test(icon), "a failed pmc is not a failed detection");
assert(/says nothing about the bridge/.test(icon), "our probe failing must not implicate the bridge");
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
assert(/>HSB</.test(rowHtml), "the HSB option is labelled simply 'HSB'");
console.log("ok  the Source row is a readout, not a form");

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
assert(!/HSB/.test(rowHtml.split("</select>")[1] || ""),
       "and nothing about a bridge after the dropdown");
console.log("ok  a webcam host gets a camera glyph, not a bridge one");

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
assert(/srcstate ok/.test(ci) && /v4l2-ctl is not installed/.test(ci),
       "an unaskable question is not a failure of the camera: " + ci);
console.log("ok  the camera glyph separates supported / unsupported-mode / none / unaskable");

console.log("\nall renderExperiments checks passed");
