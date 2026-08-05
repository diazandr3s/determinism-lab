/* Part of the Determinism Lab dashboard's front-end.
 *
 * SPLIT BY LINE RANGE, NOT BY DEPENDENCY. The files load in the order listed in
 * index.html, which is the order this code was in when it was one file -- so execution
 * order, hoisting and the shared top-level scope all behave exactly as before. Classic
 * <script> tags share one global lexical scope, so `last`, `panes`, `ui` and friends are
 * still one set of bindings; there is no module system and no build step.
 *
 * That means: DO NOT REORDER THE TAGS in index.html.
 */
// Surface JS errors on the page. Without this, a handler that throws looks exactly like a button
// that is wired up wrong, and the only way to tell them apart is to ask the user to open devtools.
(function () {
  function show(msg) {
    var el = document.getElementById("jserr");
    if (!el) return;
    el.style.display = "block";
    el.textContent = "JS ERROR: " + msg + "  —  copy this to Claude";
  }
  window.addEventListener("error", function (e) {
    show((e.message || "?") + "  @" + (e.filename || "").split("/").pop() + ":" + e.lineno);
  });
  window.addEventListener("unhandledrejection", function (e) {
    show("unhandled promise rejection: " + (e.reason && e.reason.message || e.reason));
  });
})();
// Host names come from the REGISTRY now (editable, per deployment), not from a table here. This
// was `{1: "IGX Thor T7000", ...}` -- device families masquerading as names, which is why the tab
// and the new Device Family chip would have said the same thing twice. The tab says what YOU call
// the machine; the chip says what KIND it is.
function hostName(hostId) {
  const p = profileOf(hostId);
  return (p && p.name) || ("host " + hostId);
}

// Which page is showing. Kept in the URL hash so a reload, or a link pasted to someone else,
// lands where you were rather than always on Hosts.
function showPage(name) {
  document.querySelectorAll(".page").forEach(el => {
    el.hidden = (el.id !== "page-" + name);
  });
  document.querySelectorAll("#pages .pagebtn").forEach(b => {
    b.classList.toggle("active", b.dataset.page === name);
  });
  if (location.hash.slice(1) !== name) history.replaceState(null, "", "#" + name);
  // uPlot needs an explicit pixel width and cannot follow a container, so a plot laid out while
  // its page was hidden has zero width. Re-fit on the way back in.
  if (name === "hosts" && activeHost !== null) requestAnimationFrame(() => fitPane(activeHost));
}

document.addEventListener("click", (e) => {
  const b = e.target.closest("#pages .pagebtn");
  if (b) showPage(b.dataset.page);
});
window.addEventListener("hashchange", () => showPage(location.hash.slice(1) || "home"));

/*
 * A transient confirmation, bottom-right, for an action whose RESULT IS SOMEWHERE ELSE.
 *
 * Registering an experiment was the case that forced this. Everything we tried first was
 * in-place -- the button relabelled itself, the counter beside it flashed -- and in-place is
 * precisely where the eye is not: you have just finished setting a control further up the pane,
 * and the thing that changed is a table on the Experiments page. A signal that arrives where you
 * were not looking, about a change you cannot see, reads as nothing happening. That is how a
 * button gets pressed twice, and this one queues bench minutes each time.
 *
 * So a toast, and specifically one that says WHAT was captured and offers to take you there.
 * Naming the configuration is not decoration either: the one real mistake this action invites is
 * registering the config you had staged a minute ago rather than the one you just changed, and
 * the only way to catch that is to be shown what was actually recorded.
 *
 * Not a dialog. This must not interrupt -- registering three points in a row should stay three
 * clicks, so the toasts stack and expire on their own.
 */
function toast(title, detail, action) {
  const wrap = document.getElementById("toasts");
  if (!wrap) return;
  const el = document.createElement("div");
  el.className = "toast";
  el.innerHTML =
    `<div class="ttl">${esc(title)}</div>` +
    (detail ? `<div class="det">${esc(detail)}</div>` : ``) +
    (action ? `<button class="tact">${esc(action.label)}</button>` : ``);
  if (action) el.querySelector(".tact").onclick = () => { action.run(); el.remove(); };
  wrap.appendChild(el);
  // Long enough to read a configuration summary and decide whether to follow the link; short
  // enough that a burst of registrations does not build a wall.
  setTimeout(() => {
    el.classList.add("out");
    setTimeout(() => el.remove(), 250);
  }, 5000);
}

// ---------------------------------------------------------------------------------------------
// Settings drawer: rename a machine, change what kind we think it is, remove it, or add one.
//
// FAMILY IS THE OPERATOR'S CHOICE and "detect automatically" is one of the options, not a
// mandatory first step. Someone who knows the box is a T5000 should not be blocked because it is
// powered off or its ssh key is not set up yet; someone who does not know should not have to
// guess, because a T5000 and a T7000 are one careless click apart and the mistake is silent.
// ---------------------------------------------------------------------------------------------
let FAMILY_OPTIONS = [];   // [{slug, label}], filled by the first probe or the first drawer open

async function settingsOpen(on) {
  document.getElementById("settings").hidden = !on;
  document.getElementById("settings-scrim").hidden = !on;
  if (!on) return;
  // START EMPTY, every time. The drawer is hidden rather than destroyed, so an address typed and
  // abandoned yesterday was still sitting in the field today -- and a prefilled IP does not look
  // like leftover text, it looks like the lab telling you which machine it is about to add. The
  // cleared result line matters for the same reason: "Added as host 4" above an empty form reads
  // as the state of the form you are looking at.
  document.getElementById("add-alias").value = "";
  document.getElementById("add-name").value = "";
  document.getElementById("probe-result").textContent = "";
  renderSettings();               // paint immediately from what we already have
  await ensureFamilies();         // then fill the dropdown, which needs the server
  renderSettings();
}

function familySelect(id, selected) {
  // "Other" last, and it means "go and ask the machine". Choosing a family explicitly is trusted
  // and needs no probe -- a box that is powered off can still be registered as what you know it
  // to be. Anything the probe cannot place is registered as unrecognised, which is a legitimate
  // state (K3 off, conservative sizing), not a failure.
  const opts = FAMILY_OPTIONS.map(f =>
      `<option value="${f.slug}"${f.slug === selected ? " selected" : ""}>${f.label}</option>`)
    .concat([`<option value="auto"${selected ? "" : " selected"}>Other — detect from the device</option>`]);
  return `<select id="${id}">${opts.join("")}</select>`;
}

// The family list comes from the server. Fetched once when the drawer first opens, so the
// dropdown is populated before anyone touches it rather than after a probe.
async function ensureFamilies() {
  if (FAMILY_OPTIONS.length) return;
  const res = await hostsApi({ op: "probe", alias: "" });   // no address: just asks for the list
  if (res.families) FAMILY_OPTIONS = res.families;
}

function renderSettings() {
  const rows = Object.keys(last).map(Number).sort((a, b) => a - b).map(hid => {
    const p = profileOf(hid) || {};
    const esc = s => String(s || "").replace(/"/g, "&quot;");
    // The resolved address, not the ssh alias: "IP: mini" is not an IP. Falls back to whatever
    // was typed if ssh config cannot resolve it.
    const ip = p.address || p.alias || "—";
    // One card per device rather than a flat row. Four devices of run-on text is unreadable, and
    // the card is also what makes "which Remove button did I just press" unambiguous.
    //
    // IDENTITY ONLY. What is CABLED to a device is not edited here -- that lives on the Hosts
    // page, in the Source row, beside the detection that answers most of it for you. Two editors
    // for one value drift apart, and the one next to the evidence is the one to keep.
    return `<div class="hostcard" data-host="${hid}">` +
      `<div class="hf"><i>Type</i><span>${p.device_family || "—"}</span></div>` +
      `<div class="hf"><i>IP</i><span>${ip}</span></div>` +
      `<div class="hf"><i>Name</i><input class="hname" value="${esc(p.name)}" ` +
        `data-orig="${esc(p.name)}"></div>` +
      // Buttons on their own line, so a mis-click cannot land on Remove while reaching for a
      // text field. Rename starts disabled and turns green once the name actually differs.
      `<div class="hostbtns">` +
        `<button class="pagebtn hsave" disabled>Rename</button>` +
        `<button class="pagebtn danger hdel">Remove</button>` +
      `</div></div>`;
  });
  document.getElementById("host-rows").innerHTML = rows.join("") ||
    `<p class="hint">No devices yet.</p>`;
  document.getElementById("add-family").outerHTML = familySelect("add-family", "");
}

// Enable Rename only once the name actually differs from what is stored.
document.addEventListener("input", (e) => {
  if (!e.target.classList.contains("hname")) return;
  const row = e.target.closest(".hostcard");
  const btn = row && row.querySelector(".hsave");
  if (btn) btn.disabled = (e.target.value.trim() === e.target.dataset.orig.trim())
                          || !e.target.value.trim();
});

// The front-end and the synthetic dials save on change -- no button. They are choices from fixed
// lists (or a clamped number), so there is no half-typed state a stream tick could wipe, and the
// dials have to appear the instant the front-end becomes "sim".
//
// A repaint is REQUIRED after saving, not merely nice: the achieved geometry is computed on the
// server (one rule, not two), so the "1920×1093" beside the byte count is only correct once the
// registry has come back round through the profile.
document.addEventListener("change", async (e) => {
  const row = e.target.closest(".hostcard");
  if (!row) return;
  const hid = +row.dataset.host;
  let payload = null;
  if (e.target.classList.contains("hsrc")) payload = {source: e.target.value};
  if (!payload) return;
  const res = await hostsApi(Object.assign({op: "update", host_id: hid}, payload));
  // The server hands back the RESOLVED profile. Applying it locally rather than waiting for the
  // next stream tick means the panel never shows the old geometry for a beat, which would read as
  // the edit not having taken.
  if (res.ok && res.profile && last[hid]) {
    last[hid].profile = res.profile;
    // The flow diagram is keyed on the config, not the profile, so nudge it: the front-end
    // decides which three nodes the diagram draws.
    if (panes[hid]) panes[hid].lastFlowKey = null;
  }
  renderSettings();
});

async function hostsApi(payload) {
  const r = await fetch("/hosts", { method: "POST", body: JSON.stringify(payload) });
  return r.json();
}

document.addEventListener("click", async (e) => {
  if (e.target.id === "settings-btn") return settingsOpen(true);
  if (e.target.id === "settings-close" || e.target.id === "settings-scrim") return settingsOpen(false);

  const row = e.target.closest(".hostcard");
  if (row && e.target.classList.contains("hsave")) {
    const hid = +row.dataset.host;
    const input = row.querySelector(".hname");
    const res = await hostsApi({ op: "update", host_id: hid, name: input.value.trim() });
    e.target.textContent = res.ok ? "Renamed" : "Failed";
    if (res.ok) { input.dataset.orig = input.value.trim(); e.target.disabled = true; }
    setTimeout(() => { e.target.textContent = "Rename"; }, 1400);
    return;
  }
  if (row && e.target.classList.contains("hdel")) {
    const hid = +row.dataset.host;
    if (!confirm(`Remove "${(profileOf(hid) || {}).name || hid}" from the lab?\n\n` +
                 `Its recorded runs are untouched; it just stops being shown and controlled.`)) return;
    if ((await hostsApi({ op: "remove", host_id: hid })).ok) {
      delete last[hid];
      if (tabs[hid]) { tabs[hid].remove(); delete tabs[hid]; }
      if (panes[hid]) { panes[hid].el && panes[hid].el.remove(); delete panes[hid]; }
      renderSettings();
    }
    return;
  }

  if (e.target.id === "add-go") {
    const alias = document.getElementById("add-alias").value.trim();
    const out = document.getElementById("probe-result");
    if (!alias) { out.textContent = "Enter an IP or ssh alias."; return; }
    const family = document.getElementById("add-family").value;
    // Read the name BEFORE the request: the fields are cleared on success, and it is wanted after.
    const givenName = document.getElementById("add-name").value.trim();
    // "Other" means the server probes; that takes an ssh round trip, so say something first.
    out.textContent = family === "auto" ? "Asking the device what it is…" : "Adding…";
    const res = await hostsApi({ op: "add", alias, family, name: givenName });
    // Say what the MACHINE said about itself, not just the family we mapped it to. A family slug
    // is only checkable by someone who already knows what the box is; "NVIDIA IGX Thor Developer
    // Kit Mini" is checkable by anyone who typed an address and expected a different machine —
    // which is exactly the mistake this line needs to catch, since a mistyped address probes
    // perfectly and reports the right platform for the wrong box.
    const said = (res.probe && (res.probe.product || res.probe.model || res.probe.gpus) || "")
                   .split("\n")[0];
    out.textContent = res.ok
      ? `Added as host ${res.host_id}` +
        (res.family ? ` — ${res.family}.` : ` — device not recognised, registered as unknown.`) +
        (said ? `\nThe device reports itself as: ${said}` : ``) +
        (res.restart_required
           ? `\nSet it up with agents, then restart the dashboard to start streaming its metrics.`
           : `\nBeing watched now — set it up with agents.`)
      : `Failed: ${res.error || "unknown error"}`;
    if (res.ok) {
      document.getElementById("add-alias").value = "";
      document.getElementById("add-name").value = "";
      // Repaint the list below, or the machine you just added is missing from the drawer you are
      // still looking at -- it only appeared after closing and reopening it, which reads as the
      // Add having failed quietly. The rows are built from `last`, which the stream fills in, so
      // seed the new host from what the server just told us rather than waiting a tick for it:
      // at 15 Hz the wait is short, but "short" and "happened" are different things to a person
      // deciding whether to press Add again.
      if (!last[res.host_id]) {
        last[res.host_id] = {profile: {host_id: res.host_id, name: givenName || alias, alias,
                                       device_family: res.family || ""}};
      }
      renderSettings();
    }
    return;
  }
});
// Per-host determinism-knob capability. rt: PREEMPT_RT kernel (K1 real-time priority). greenctx:
// CUDA green-context SM partitioning (K3) — a DISCRETE-GPU feature, so only the T7000's RTX PRO
// 6000 dGPU; the Mini/Spark integrated GPUs can't. Unknown hosts default to full capability.
// rt: PREEMPT_RT kernel (the RTOS knob). greenctx: CUDA green-context SM partitioning (works on
// discrete AND Tegra iGPUs — verified). igpu: has a SEPARATE iGPU to move graphics onto, so the
// compute GPU can stay clean; only true where there are two GPUs (T7000 = dGPU + Thor iGPU).
const HOST_CAPS = {
  1: {rt: true,  greenctx: true,  igpu: true,  distributed: true},   // T7000: PREEMPT_RT, dGPU + Thor iGPU
  2: {rt: true,  greenctx: true,  igpu: false, distributed: true},   // Mini: PREEMPT_RT, Thor iGPU only; HSB via LinuxReceiverOp (no RDMA NIC)
  3: {rt: false, greenctx: true,  igpu: false, distributed: true},   // Spark: stock DGX-OS (non-RT), GB10 iGPU only
};
// `distributed` here is only a FALLBACK for the moment before the host has been probed. The
// authoritative answer is h.distributed_built, which the aggregator reads off the machine.
//
// This entry used to be hardcoded false with the note "critical_path_distributed is only built where the HSB
// stack is". That was true when written and later simply wrong: the webcam host got the
// distributed build, runs both distributed smoke cases, and still had the button greyed out --
// the UI was refusing a capability the machine actually had. Ask the host, do not assume.
const caps = hostId => HOST_CAPS[hostId] || {rt: true, greenctx: true, distributed: true};
// Critical kernel options — what actually runs between frame-received and
// result-ready. The measurement is identical for all of them, so they are directly comparable.
// The row is already labelled "Critical Workload", so the options only need the state itself.
// N-Body is "tunable", not "heavy": at 16k bodies it is lighter than ROI Mean is at 4K.
const KERNELS = [
  ["off",   "Off"],
  ["roi",   "ROI Mean (light)"],
  ["nbody", "N-Body (tunable)"],
];
// N-body dial. Work is N² interactions, so latency scales quadratically: the top of the range
// deliberately overruns the 16.7 ms frame budget so "missing the deadline" is demonstrable.
const BODIES_MIN = 16384, BODIES_MAX = 262144, BODIES_STEP = 16384;
const fmtK = n => `${Math.round(n / 1024)}k`;
// AI input resolution — the antagonist's intensity dial. The AI branch runs at frame rate, so
// resolution is what decides how much of each 16.7 ms period it occupies. Depth Anything V3
// SMALL (Apache-2.0) exports a genuinely dynamic-shape graph, so ONE engine serves every size:
// changing this is a restart, not a rebuild. Sizes must be multiples of 14 (ViT patch size).
// Percentages are MEASURED on the T7000 dGPU with DA3-BASE: share of the 16.7 ms frame budget
// consumed by one inference, i.e. the AI branch's duty cycle at 60 fps.
// Antagonist model. Both are Apache-2.0 and both are installed on every host, built for that
// host's GPU architecture -- the comparison is only meaningful if every machine runs the same
// network. DA3-LARGE/GIANT are CC-BY-NC and deliberately excluded.
//
// Which to pick is a judgement about what you want to show. BASE is the heavier antagonist and
// is over budget on the integrated parts at mid resolutions -- a legitimate demo state. SMALL is
// what shows a pipeline that is genuinely contended and still holding, which is usually the more
// useful field message on an iGPU.
const AI_MODEL_LABELS = {
  "DA3-SMALL": "DA3 SMALL · 80M",
  "DA3-BASE":  "DA3 BASE · 120M",
};
// Labels carry a QUALITATIVE tier, not a percentage. They used to quote a measured duty cycle,
// but that figure was only ever true for one model on one GPU: the same resolution costs about
// half as much under SMALL as under BASE, and roughly twice as much on an integrated part as on
// the discrete one. With the model selectable a fixed number would be wrong for most
// model x platform combinations, so the measured reference moved to the tooltip, where it can
// say what it was measured on.
const AI_SIZES = [
  [294,  "294² · light"],
  [504,  "504² · moderate"],
  [714,  "714² · heavy"],
  [1008, "1008² · near saturation"],
  [1400, "1400² · over budget"],
];
// Core assignment used by the Pin Cores & Threads knob (mirrors the app defaults).
const CORES = {critical: 7, load: 9, dispatcher: 5};
// Which nvidia-smi index the measured pipeline actually runs on, per host. NOTE this is the
// nvidia-smi index, NOT the CUDA ordinal -- on the T7000 the dGPU is nvidia-smi 1 but CUDA 0.
const MEASURED_GPU_INDEX = {1: 1, 2: 0, 3: 0};
// Green-context SM geometry per host. `step` is the smallest group the driver will realize:
// the dGPU splits 188 SMs into 4-SM groups; the GB10 realizes 16-SM groups, which is why [8,40]
// crashes there while [16,32] works. Hosts whose granularity has NOT been probed get no slider
// rather than a guess -- an unrealizable split fails at graph activation, not at set-up.
// Determined by LAUNCHING the app at each candidate split and checking frames actually flow, not
// by asking the driver: cuDevSmResourceSplitByCount answers a different question than the one that
// matters. Holoscan derives its own min_sm_count from the requested pair and picks a `flags` value
// that is not predictable from outside — observed flags:1 on Thor and flags:0 on GB10 for
// otherwise similar requests — and a split the driver calls realizable can still die at graph
// activation. scripts/probe_greenctx.py reports the driver's view; the grid below is what ran.
// Green-context geometry, the measured N-body floor and the device family now arrive FROM THE
// SERVER, in each host's payload under `profile` (see dashboard/server/platform_profile.py).
//
// They used to be three const tables right here, and the one below this comment carried its own
// warning: "Must agree with the aggregator's GREENCTX_SMS — they are two copies of one fact, and
// the pair is a drift risk worth collapsing once the server publishes geometry to the UI." That
// is what happened. Adding a machine is now one entry on the server and nothing at all here.
function profileOf(hostId) { return (last[hostId] && last[hostId].profile) || null; }
function geomOf(hostId) { const p = profileOf(hostId); return (p && p.greenctx) || null; }
// The four measurement spans, in pipeline order for the tab strip. `key` matches the DOM ids
// created by mkRow and the stats_/chart_ field suffixes from the aggregator.
// `key` is the DOM/tab id; `field` is the aggregator's stats_/chart_ suffix. These differ, and
// conflating them is what made every tab report "No samples yet" while the server was sending
// full statistics: the lookup was stats_c / stats_p / stats_t / stats_a, none of which exist.
const MEASURES = [
  {key: "t", field: "transport", label: "Photon → Memory"},
  {key: "p", field: "prep",      label: "Frame Preparation"},
  {key: "c", field: "compute",   label: "Critical Compute"},
  {key: "a", field: "ai",        label: "AI Workload"},
];
const MEASURE_FIELD = Object.fromEntries(MEASURES.map(m => [m.key, m.field]));
// Global, not per-host: when comparing machines you almost always want the same measurement on
// each, and a per-host selection makes the tabs disagree as you switch devices.
let activeMeasure = "c";
const panes = {};   // host_id -> {el, plot, data, hist}
const tabs = {};    // host_id -> tab element
let activeHost = null;
const last = {};    // host_id -> last server snapshot (drives status/stats/chart)
// Optimistic graphics state, held until the SERVER agrees. graphics_enabled is refreshed by a
// host probe every 5 s, but SSE snapshots arrive at 15 Hz -- so writing the optimistic value into
// `last` survived about 67 ms before a snapshot still carrying the OLD value overwrote it. The
// switch visibly flipped on and straight back off, and the click looked ignored, so you had to
// click again. One frame of optimism is useless against a 5 s confirmation; hold the intent for
// as long as confirmation can take. host_id -> {want, until}.
const gfxPending = {};
// Desired config the buttons reflect, decoupled from the server. Buttons flip this
// instantly; whether that restarts the pipeline depends on whether it's running.
// host_id -> {load, cam, depth, pendingStart, pendingSince, runIdAtClick}
const ui = {};
// "idle" (not "offline") because the status describes the measurement APP, not the machine — the
// host is up and its graphics switch still works. "unreachable" is the genuinely-offline case.
const STATUS_LABEL = {live: "live", starting: "starting up", restarting: "restarting",
                      stopping: "shutting down", offline: "idle", unreachable: "unreachable"};
// Global, but drawn per pane at the end of each measurement tab strip -- see setLockY.
// `var`, not `let`: charts.js assigns it and loads after this file, and a `let` in one
// script is still one binding across the shared global scope, but the assignment reads
// better as a plain global here.
let lockY = false;

function mkPlot(containerId, label, color) {
  const opts = {
    width: 640, height: 220, cursor: {show: false},
    scales: {x: {time: false}, y: {auto: true}},
    axes: [
      {stroke: "#8b949e", grid: {stroke: "#21262d"}, ticks: {stroke: "#30363d"}},
      {stroke: "#8b949e", grid: {stroke: "#21262d"}, ticks: {stroke: "#30363d"},
       label: label, labelSize: 30},
    ],
    series: [
      {},
      {label: label, stroke: color, width: 1, points: {show: false}},
    ],
    legend: {show: false},
  };
  return new uPlot(opts, [[], []], document.getElementById(containerId));
}

function mkRow(hostId, key, cls, title, sub) {
  // key: "t" (photon->memory / transport) or "c" (critical compute)
  // The full "what's measured" explanation lives in a hover panel on the title rather than as
  // permanent body text — it is reference material, not something to read every time.
  return `
    <div class="mrow" id="mrow-${key}-${hostId}">
      <h3 class="rowtitle tip ${cls}" id="rowtitle-${key}-${hostId}">${title}` +
        // The clock-drift pill sits between this row's title and its grey subtitle, and only on
        // this row. Photon→memory is the ONE span that subtracts an FPGA stamp from a host stamp,
        // so it is the only one drift can corrupt -- the other three are host-clock differences
        // taken in a single domain and are unaffected. Up in the status strip it was a claim about
        // the whole machine, which is not what it means.
        (key === "t" ? `<span class="driftpill" id="driftpill-${hostId}"></span>` : ``) + `
        <span class="rowsub" id="rowsub-${key}-${hostId}">${sub}</span>` +
        (key === "t" ? `<span class="rowsub" id="driftnote-${hostId}"></span>` : ``) + `</h3>
      <div class="mbody">
        <div class="stats" id="stats-${key}-${hostId}"></div>
        <div class="charts">
          <div id="chart-${key}-${hostId}"></div>
          <canvas class="hist" id="hist-${key}-${hostId}"></canvas>
        </div>
      </div>
      <div class="unavail" id="unavail-${key}-${hostId}"></div>
    </div>`;
}

function mkPane(hostId) {
  const el = document.createElement("div");
  el.className = "pane";
  el.innerHTML = `
    <div class="panehead">
      <!-- WHAT the machine is, before HOW it is doing. The tab carries the name you gave it,
           which by design says nothing about the silicon; this says which platform's numbers
           you are looking at, and it is the first thing you need in order to read the rest. -->
      <span class="devfam" id="devfam-${hostId}"></span>
      <h2>Status:</h2>
      <span class="status" id="status-${hostId}"></span>
      <span class="gpus" id="gpuload-${hostId}"></span>
    </div>
    <!-- RUN CONTROLS on their own row, not crowded into the status line. Start/Stop on the left
         because they are what you reach for; registering on the right because it is the other
         thing you do to a configured device. -->
    <div class="runbar">
      <span class="actions" id="actions-${hostId}"></span>
      <span class="benchslot" id="bench-${hostId}"></span>
    </div>
    <!-- RESERVED, always present, usually empty. The pending-changes warning used to appear
         beside the buttons and shove them sideways as it arrived -- so the thing you were about
         to click moved at the moment you were told to click it. Giving it its own line costs one
         row of whitespace and makes the buttons stay put. -->
    <div class="pendbar" id="pending-${hostId}"></div>
    <!-- A device that is registered but not yet brought up. Every control below would fail on it
         -- there is no build to start and no engine to load -- so it gets this instead. -->
    <div class="notsetup" id="notsetup-${hostId}" hidden>
      <b>New host device. Please set up using agents.</b>
      Registered, but nothing has been built or run on it yet.<br>
      This pane fills in on its own once the device produces its first measurements.
    </div>
    <!-- Wrapped, not omitted: the ids below are written to from a dozen places, and a pane
         missing them would turn "not set up yet" into a page full of null dereferences. -->
    <div id="panebody-${hostId}">
      <div class="tags" id="tags-${hostId}"></div>
      <div class="controls" id="controls-${hostId}"></div>
      <div class="flow" id="flow-${hostId}"></div>
      <div class="mtabs" id="mtabs-${hostId}"></div>
      ${mkRow(hostId, "c", "c", "Critical Compute", "the application kernel")}
      ${mkRow(hostId, "p", "p", "Frame Preparation", "CSI unpack + demosaic")}
      ${mkRow(hostId, "t", "t", "Photon &rarr; Memory", "sensor readout + transport")}
      ${mkRow(hostId, "a", "a", "AI Workload", "Depth Anything, end to end")}
      <!-- LOGS, last and closed.
           The app's own journal from the device, so a failure can be read here instead of in a
           second terminal. Closed by default and fetched only when opened: the charts are what
           this page is for, and a journal read is an ssh round trip that must not ride the 15 Hz
           stream. Last on the page because you come to it after the numbers have disappointed
           you. -->
      <details class="ctlsec logsec" id="logsec-${hostId}"
               ontoggle="onLogsToggle(${hostId}, this.open)">
        <summary>Logs</summary>
        <div class="logbar">
          <button class="pagebtn" onclick="fetchLogs(${hostId})">Load log</button>
          <select class="sel" id="loglines-${hostId}">
            <option value="200" selected>last 200 lines</option>
            <option value="500">last 500 lines</option>
            <option value="2000">last 2000 lines</option>
          </select>
          <span class="spacer"></span>
          <span class="qmeta" id="logwhen-${hostId}"></span>
        </div>
        <pre class="logpre" id="logpre-${hostId}">not loaded yet</pre>
      </details>
    </div>`;
  document.getElementById("panes").appendChild(el);

  const plotT = mkPlot(`chart-t-${hostId}`, "photon→memory (ms)", "#d29922");
  const plotC = mkPlot(`chart-c-${hostId}`, "compute (ms)", "#58a6ff");
  const plotP = mkPlot(`chart-p-${hostId}`, "frame prep (ms)", "#3fb950");
  const plotA = mkPlot(`chart-a-${hostId}`, "AI branch (ms)", "#f85149");
  panes[hostId] = {
    el, plotT, plotC, plotP, plotA,
    histT: document.getElementById(`hist-t-${hostId}`),
    histC: document.getElementById(`hist-c-${hostId}`),
    histP: document.getElementById(`hist-p-${hostId}`),
    histA: document.getElementById(`hist-a-${hostId}`),
  };
}

/*
 * LOGS: the device's own journal, fetched on demand.
 *
 * Deliberately NOT on the stream. The stream carries every host at 15 Hz; a journal read is an ssh
 * round trip, and putting one in that loop would load the measured machine harder than the thing
 * being measured. So: fetched when the section is opened, when Refresh is pressed, and on a slow
 * timer only while the section is actually open and auto-refresh is ticked.
 *
 * The timer is per host and cleared on close. Without that, opening Logs on three devices and
 * navigating away would leave three ssh polls running for the rest of the session -- invisible,
 * because nothing on screen would be showing their output.
 */
/*
 * LOGS: pulled by hand, once, when you ask for it.
 *
 * There is no timer. There was one, at 5 s, and it was the wrong shape for this lab: the host is
 * supposed to be running the app and as close to nothing else as possible, and a periodic read is
 * a periodic disturbance whether or not anyone is looking at the output. A log is read when
 * something has gone wrong, which is a moment a person recognises and a timer cannot.
 *
 * What is left is cheap -- `tail` on a plain file rather than a journald decode, roughly 60x less
 * work on the device -- but the button is still refused while the benchmark driver is capturing,
 * and the server enforces that rather than trusting the greyed-out button.
 */
function benchRunning() {
  return Object.values(last).some(h => h && h.bench && h.bench.run && h.bench.run.active);
}

function onLogsToggle(hostId, open) {
  // Opening no longer fetches either: opening a section is a glance, not a request. The one
  // deliberate act is the button.
  if (!open) return;
  const when = document.getElementById(`logwhen-${hostId}`);
  const pre = document.getElementById(`logpre-${hostId}`);
  if (pre && !pre.dataset.loaded) pre.textContent = "press Load log to read it from the device";
  if (when) when.textContent = "";
}

async function fetchLogs(hostId) {
  const pre = document.getElementById(`logpre-${hostId}`);
  const when = document.getElementById(`logwhen-${hostId}`);
  const sel = document.getElementById(`loglines-${hostId}`);
  if (!pre) return;
  const lines = sel ? +sel.value : 200;
  if (benchRunning()) {
    // Says why, where the answer would have appeared. The server refuses too -- this is the
    // courteous half, not the enforcement.
    if (when) when.textContent = "";
    pre.textContent = "A benchmark is capturing. The device is left alone while it measures — "
      + "stop the run, or wait for it to finish.";
    return;
  }
  // Only says "loading" on the FIRST fetch. On a refresh the old text stays put until the new one
  // arrives, so an auto-refreshing pane does not blink every five seconds.
  if (!pre.dataset.loaded) pre.textContent = "loading…";
  if (when) when.textContent = "reading…";
  try {
    const res = await fetch(`/logs?host_id=${hostId}&lines=${lines}`);
    const j = await res.json();
    if (j && j.ok) {
      // NOTHING NEW -> NO DOM WRITE. Between runs the journal does not move, so an auto-refresh
      // would otherwise replace a few thousand lines of identical text every 5 s and force a full
      // relayout of the pane for no change at all. This is the common case, not the rare one.
      if (pre.dataset.loaded && pre.textContent === (j.text || "(empty)")) {
        if (when) when.textContent = new Date().toLocaleTimeString() + " · unchanged";
        return;
      }
      // Was the view pinned to the bottom before this repaint? If so, keep it there -- that is
      // what "follow the log" means. If the user has scrolled up to read something, leave them
      // where they are; yanking them back is the thing that makes a live log unusable.
      const atBottom = pre.scrollHeight - pre.scrollTop - pre.clientHeight < 40;
      pre.textContent = j.text || "(empty)";
      pre.dataset.loaded = "1";
      if (atBottom) pre.scrollTop = pre.scrollHeight;
      if (when) when.textContent = new Date().toLocaleTimeString();
    } else {
      pre.textContent = (j && j.error) || "could not read the log";
      if (when) when.textContent = "failed";
    }
  } catch (e) {
    // The dashboard itself is unreachable, which the rest of the page will also be showing.
    if (when) when.textContent = "no answer from the dashboard";
  }
}
