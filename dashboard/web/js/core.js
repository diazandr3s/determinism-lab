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
    el.textContent = "JS ERROR: " + msg + "  —  copy this to your setup agent or support";
  }
  window.addEventListener("error", function (e) {
    show((e.message || "?") + "  @" + (e.filename || "").split("/").pop() + ":" + e.lineno);
  });
  window.addEventListener("unhandledrejection", function (e) {
    show("unhandled promise rejection: " + (e.reason && e.reason.message || e.reason));
  });
})();

// One acknowledged JSON path for every mutating action. The server replaces the meta placeholder
// with a random per-process token and verifies it together with Origin, preventing an unrelated
// web page from driving a loopback-only controller. Tests that load index.html directly retain an
// empty token and exercise the same response/error handling.
function sessionToken() {
  const value = (document.querySelector('meta[name="determinism-token"]') || {}).content || "";
  return value.startsWith("__") ? "" : value;
}

async function apiJson(path, payload, options = {}) {
  const headers = {"Accept": "application/json"};
  const token = sessionToken();
  if (token) headers["X-Determinism-Token"] = token;
  const init = {method: options.method || (payload === undefined ? "GET" : "POST"), headers};
  if (payload !== undefined) {
    headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(payload);
  }
  const response = await fetch(path, init);
  let result = null;
  try { result = await response.json(); }
  catch (_) { throw new Error(`controller returned ${response.status} without JSON`); }
  if (!response.ok || (result && result.ok === false)) {
    const error = new Error((result && result.error) ||
                            `controller request failed (${response.status})`);
    if (result && typeof result === "object") error.payload = result;
    throw error;
  }
  return result;
}

// A device lease conflict is an expected coordination outcome, not a JavaScript failure. It can
// happen when another dashboard/labctl command owns the target, or in the narrow hand-off after a
// benchmark reports its last sample but before teardown releases the lease. Keep that distinction
// in one place so every button gives the same useful answer and no rejected click promise reaches
// the global JS-error banner.
function isDeviceReservationError(error) {
  const message = error && error.message ? error.message : String(error || "");
  return /device is reserved|(?:operations?|controls?) (?:are|is) locked|temporarily unavailable/i
    .test(message);
}

function reportUiActionError(title, error) {
  const message = error && error.message ? error.message : String(error || "request failed");
  if (isDeviceReservationError(error)) {
    toast("Device temporarily unavailable",
          "Another benchmark or maintenance operation is still finishing. Wait a moment, then try again.");
    return;
  }
  toast(title, message);
}

// Inline onclick handlers do not await returned promises. Public async UI actions therefore must
// terminate their own rejection path; otherwise browsers correctly report an unhandled promise.
function runUiAction(title, action) {
  return Promise.resolve().then(action).catch(error => {
    reportUiActionError(title, error);
    return null;
  });
}

async function downloadExport(fmt, hostId = null) {
  const headers = {"Accept": "application/octet-stream", "Content-Type": "application/json"};
  const token = sessionToken();
  if (token) headers["X-Determinism-Token"] = token;
  const wireFmt = fmt === "zip" ? "bundle" : fmt;
  const payload = {fmt: wireFmt};
  if (hostId !== null) payload.host_id = hostId;
  const response = await fetch("/benchmark/export", {
    method: "POST", headers, body: JSON.stringify(payload)
  });
  if (!response.ok) {
    let message = `export failed (${response.status})`;
    try { message = (await response.json()).error || message; } catch (_) {}
    throw new Error(message);
  }
  const blob = await response.blob();
  const disposition = response.headers.get("Content-Disposition") || "";
  const match = disposition.match(/filename="([A-Za-z0-9_.-]+)"/);
  const fallbackExt = wireFmt === "bundle" ? "zip" : wireFmt;
  const filename = match ? match[1] : `determinism-lab-benchmark.${fallbackExt}`;
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = filename;
  document.body.appendChild(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 0);
  return {filename, blob};
}

async function exportResults(fmt, hostId = null) {
  try {
    const result = await downloadExport(fmt, hostId);
    let detail = result.filename;
    if ((fmt === "bundle" || fmt === "zip") && globalThis.crypto && crypto.subtle) {
      const digest = await crypto.subtle.digest("SHA-256", await result.blob.arrayBuffer());
      const sha256 = Array.from(new Uint8Array(digest), byte =>
        byte.toString(16).padStart(2, "0")).join("");
      detail += ` · SHA-256 ${sha256}`;
    }
    toast("Results exported", detail);
  } catch (err) {
    toast("Export failed", err.message || String(err));
  }
}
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
// FAMILY IS REVIEWED INPUT. The server always probes the target before registration and rejects a
// selected family that contradicts recognised device facts. "Detect automatically" is the normal
// choice; the explicit list is useful for new platforms whose identifying strings are not yet in
// the catalog.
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
  // "Other" last. The machine is probed for every choice; this option asks the server to infer the
  // family instead of comparing the response with an explicit selection.
  const opts = FAMILY_OPTIONS.map(f =>
      `<option value="${esc(f.slug)}"${f.slug === selected ? " selected" : ""}>${esc(f.label)}</option>`)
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
      `<div class="hf"><i>Type</i><span>${esc(p.device_family || "—")}</span></div>` +
      `<div class="hf"><i>IP</i><span>${esc(ip)}</span></div>` +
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
document.addEventListener("change", (e) => runUiAction("Device update failed", async () => {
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
}));

async function hostsApi(payload) {
  return apiJson("/hosts", payload);
}

document.addEventListener("click", (e) => runUiAction("Settings action failed", async () => {
  if (e.target.id === "settings-btn") return await settingsOpen(true);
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
    const button = e.target;
    button.disabled = true;
    out.textContent = "Checking SSH and device identity…";
    try {
      const res = await hostsApi({ op: "add", alias, family, name: givenName });
      // Say what the MACHINE said about itself, not just the family we mapped it to. This catches
      // a valid-but-wrong address before a colleague starts onboarding the wrong physical box.
      const said = (res.probe && (res.probe.product || res.probe.model || res.probe.gpus) || "")
                     .split("\n")[0];
      const next = res.next || {};
      out.textContent = `Verified and added as host ${res.host_id}` +
        (res.family ? ` — ${res.family}.` : ` — platform family not recognised.`) +
        (said ? `\nThe device reports itself as: ${said}` : ``) +
        `\nState: onboarding required.` +
        (next.agent_prompt ? `\n\nGive your agent this prompt:\n${next.agent_prompt}` : ``) +
        (next.manual_command ? `\n\nManual equivalent:\n${next.manual_command}` : ``);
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
    } catch (error) {
      out.textContent = `Could not add device: ${error.message || error}` +
        `\nCheck passwordless SSH from this controller, then try again.`;
    } finally {
      button.disabled = false;
    }
    return;
  }
}));
// The server injects the validated catalog from catalog/catalog.json into the page.
// Runtime capability and identity never come from the catalog or a numeric host slot: they are
// facts reported in the host profile. Unknown/unprobed capability is conservative (off), because
// a control that silently degrades makes the resulting benchmark provenance false.
const LAB_CATALOG = globalThis.DETERMINISM_CATALOG || {
  applications: [], sources: [], workloads: [], metrics: [], platforms: []
};
const catalogItems = section => Array.isArray(LAB_CATALOG[section])
  ? LAB_CATALOG[section] : [];
const catalogItem = (section, id) => catalogItems(section).find(x => x.id === id) || null;
const APPLICATIONS = catalogItems("applications");
const applicationById = id => APPLICATIONS.find(app => app.id === id) || null;
const DEFAULT_APPLICATION = applicationById(LAB_CATALOG.default_application_id) ||
  APPLICATIONS[0] || null;
const applicationForTopology = distributed => {
  const topology = distributed ? "distributed" : "single-process";
  return APPLICATIONS.find(app => app.topology === topology) ||
    (distributed ? null : DEFAULT_APPLICATION);
};
function caps(hostId) {
  const p = profileOf(hostId) || {};
  const c = p.capabilities || {};
  const h = last[hostId] || {};
  const live = h.capabilities || {};
  return {
    rt: c.rt_kernel === true || c.k1 === true ||
        live.rt_kernel === true || live.rt_available === true,
    greenctx: (!!p.greenctx || c.greenctx === true || live.greenctx === true) &&
              c.k3 !== false && live.k3 !== false,
    igpu: c.separate_graphics_gpu === true || live.graphics_separate_gpu === true || live.igpu === true,
    distributed: h.distributed_built === true || c.distributed === true ||
                 c.distributed_built === true || live.distributed === true ||
                 live.distributed_built === true,
  };
}
// Critical kernel options — the selected workload inside the receiver-to-result host path.
// Comparisons use the full t1->t2 Critical Host Path; the tf->t2 component is an asynchronous
// diagnostic and must not be interpreted as kernel-only execution time.
// The row is already labelled "Critical Workload", so the options only need the state itself.
// N-Body is "tunable", not "heavy": at 16k bodies it is lighter than ROI Mean is at 4K.
const KERNELS = catalogItems("workloads")
  .filter(w => w.kind === "critical-kernel")
  .map(w => [w.id, w.label]);
// N-body dial. Work is N² interactions, so latency scales quadratically: the top of the range
// deliberately overruns the 16.7 ms frame budget so "missing the deadline" is demonstrable.
const NBODY_SPEC = catalogItem("workloads", "nbody") || {};
const NBODY_DIAL = (NBODY_SPEC.settings || []).find(x => x.id === "bodies") || {};
const BODIES_MIN = NBODY_DIAL.minimum ?? 16384;
const BODIES_MAX = NBODY_DIAL.maximum ?? 262144;
const BODIES_STEP = NBODY_DIAL.step ?? 16384;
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
const AI_SPEC = catalogItem("workloads", "depth-anything-v3") || {};
const AI_MODEL_LABELS = Object.fromEntries((AI_SPEC.models || []).map(m => [m.id, m.label]));
const AI_MODEL_IDS = (AI_SPEC.models || []).map(m => m.id);
const DEFAULT_AI_MODEL = AI_MODEL_IDS.includes(AI_SPEC.default_model_id)
  ? AI_SPEC.default_model_id : (AI_MODEL_IDS[0] || "");
// Labels carry a QUALITATIVE tier, not a percentage. They used to quote a measured duty cycle,
// but that figure was only ever true for one model on one GPU: the same resolution costs about
// half as much under SMALL as under BASE, and roughly twice as much on an integrated part as on
// the discrete one. With the model selectable a fixed number would be wrong for most
// model x platform combinations, so the measured reference moved to the tooltip, where it can
// say what it was measured on.
const AI_SIZE_TIERS = ["light", "moderate", "heavy", "near saturation", "over budget"];
const AI_SIZES = (AI_SPEC.input_sizes || [294, 504, 714, 1008, 1400])
  .map((size, i) => [size, `${size}² · ${AI_SIZE_TIERS[i] || "custom"}`]);
// Core assignment used by the Pin Cores & Threads knob (mirrors the app defaults).
const CORES = {critical: 7, load: 9, dispatcher: 5};
const SCHEDULING_SCHEMA = "determinism-lab/scheduling/v1";
function defaultScheduling(rtos = false, pin = false) {
  const cfg = {
    schema: SCHEDULING_SCHEMA,
    scheduler: {type: "event_based", event_based: {worker_threads: 3,
      queue_stealing: true, worker_postcheck_fastpath: true, log_perf_stats: false}},
    dispatcher: {policy: "other", cpu: null},
    roles: {
      critical: {pool: "shared", policy: "other", cpu_set: []},
      ai: {pool: "shared", policy: "other", cpu_set: []},
    },
    branch_flow: {
      critical: {mode: "backpressure", capacity: 1},
      ai: {mode: "backpressure", capacity: 1},
    },
    pm_qos_latency_us: null,
  };
  if (rtos) {
    cfg.dispatcher = {policy: "fifo", priority: 80, cpu: CORES.dispatcher};
    cfg.roles.critical = {pool: "dedicated", policy: "fifo", priority: 80, cpu_set: []};
    cfg.pm_qos_latency_us = 0;
  }
  if (pin) {
    cfg.roles.critical.pool = "dedicated";
    cfg.roles.critical.cpu_set = [CORES.critical];
    cfg.roles.ai = {pool: "dedicated", policy: "other", cpu_set: [CORES.load]};
  }
  return cfg;
}
function cloneConfig(value) { return JSON.parse(JSON.stringify(value)); }
// nvidia-smi index is a probed/profile fact, not a host-id convention. NOTE this is not the CUDA
// ordinal; on multi-GPU systems those indices can differ.
const measuredGpuIndex = hostId => {
  const p = profileOf(hostId) || {};
  return Number.isInteger(p.nvsmi_index) ? p.nvsmi_index : undefined;
};
// Green-context geometry defines the slider request surface, not a promise that every point will
// activate. Unknown platforms get no K3 control rather than guessed geometry; known platforms
// send the selected split unchanged and let the target runtime decide. A rejection is shown as a
// failed run, with the exact command and device output available under Logs.
// Green-context geometry, the measured N-body floor and the device family now arrive FROM THE
// SERVER, in each host's payload under `profile` (see dashboard/server/platform_profile.py).
//
// They used to be three const tables right here, and the one below this comment carried its own
// warning: "Must agree with the aggregator's GREENCTX_SMS — they are two copies of one fact, and
// the pair is a drift risk worth collapsing once the server publishes geometry to the UI." That
// is what happened. Adding a machine is now one entry on the server and nothing at all here.
function profileOf(hostId) { return (last[hostId] && last[hostId].profile) || null; }
function geomOf(hostId) { const p = profileOf(hostId); return (p && p.greenctx) || null; }
// Measurement spans, in catalog order for the tab strip. `key` matches the DOM ids
// created by mkRow and the stats_/chart_ field suffixes from the aggregator.
// `key` is the DOM/tab id; `field` is the aggregator's stats_/chart_ suffix. These differ, and
// conflating them is what made every tab report "No samples yet" while the server was sending
// full statistics: the lookup was stats_c / stats_p / stats_t / stats_a, none of which exist.
const MEASURES = catalogItems("metrics")
  .filter(m => m.kind === "span" && ["primary", "technical", "pipeline"].includes(m.ui_group) &&
               m.ui_key && m.state_field)
  .map(m => ({
    key: m.ui_key, field: m.state_field, label: m.label, metricId: m.id,
    color: /^#[0-9a-f]{6}$/i.test(m.ui_color || "") ? m.ui_color : "#8b949e",
    subtitle: m.ui_subtitle || "measured span",
    chartLabel: m.chart_label || `${m.label} (ms)`,
    availabilityField: m.availability_field || null,
    unavailableReason: m.unavailable_reason || "This measurement is unavailable in this configuration.",
    emptyReason: m.empty_reason || "No samples yet — start the app, or wait for the first frames.",
    lockScale: m.lock_scale === true,
    clockDomain: m.clock_domain || "host",
    uiGroup: m.ui_group || "primary",
  }));
// Registered benchmark experiments are launchable reference applications only. Observe-only
// custom metrics remain available in the live artifact pane, but must not create empty columns in
// the reference benchmark table merely because a colleague added a catalog adapter.
const BENCHMARK_METRIC_IDS = new Set(APPLICATIONS
  .filter(app => app.runner_adapter !== "host-span-artifact")
  .flatMap(app => app.metric_ids || []));
const BENCHMARK_MEASURES = MEASURES.filter(m =>
  BENCHMARK_METRIC_IDS.has(m.metricId) && m.uiGroup !== "technical");
const MEASURE_FIELD = Object.fromEntries(MEASURES.map(m => [m.key, m.field]));
// Reference panes start on the comparison-grade whole host path. Selection itself is kept per
// application/pane: a custom app can have a disjoint metric set, so one global active key would put
// an unsupported reference metric on screen when opening its artifact (and vice versa).
const DEFAULT_REFERENCE_MEASURE_KEY =
  (MEASURES.find(m => m.metricId === "critical_host_path") || MEASURES[0] || {key: "h"}).key;
const panes = {};   // host_id -> {el, plot, data, hist}
const tabs = {};    // host_id -> tab element
let activeHost = null;
const last = {};    // host_id -> last server snapshot (drives status/stats/chart)
// Desired config the buttons reflect, decoupled from the server. Buttons flip this
// instantly; whether that restarts the pipeline depends on whether it's running.
// host_id -> {load, cam, depth, pendingStart, pendingSince, runIdAtClick}
const ui = {};
// "idle" (not "offline") because the status describes the measurement APP, not the machine — the
// host is up and its graphics switch still works. "unreachable" is the genuinely-offline case.
const STATUS_LABEL = {live: "live", starting: "starting up", restarting: "restarting",
                      stopping: "shutting down", offline: "idle", unreachable: "unreachable",
                      failed: "failed"};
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

function mkRow(hostId, metric) {
  const {key, label: title, subtitle: sub, color} = metric;
  const crossesClockDomains = metric.clockDomain === "source-to-host";
  // The full "what's measured" explanation lives in a hover panel on the title rather than as
  // permanent body text — it is reference material, not something to read every time.
  return `
    <div class="mrow" id="mrow-${key}-${hostId}">
      <h3 class="rowtitle tip" style="color:${color}" id="rowtitle-${key}-${hostId}">${esc(title)}` +
        // The clock-drift pill sits between this row's title and its grey subtitle, and only on
        // this row. The source-to-host observation is the one span whose qualification depends on
        // source clock/event semantics; same-clock host spans and HSB readout are independent.
        (crossesClockDomains ? `<span class="driftpill" id="driftpill-${hostId}"></span>` : ``) + `
        <span class="rowsub" id="rowsub-${key}-${hostId}">${esc(sub)}</span>` +
        (crossesClockDomains ? `<span class="rowsub" id="driftnote-${hostId}"></span>` : ``) + `</h3>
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
      <span class="monitorpaused" id="monitorpaused-${hostId}" hidden>Live charts paused for benchmark</span>
    </div>
    <div class="benchlock" id="benchlock-${hostId}" role="status" hidden>
      <div><b>Host controls temporarily locked</b><br>
        Registered experiments are running. Device controls are locked, and live monitoring may
        pause during capture, to protect the measurement.</div>
      <button class="pagebtn" onclick="showPage('experiments')">View Experiments</button>
    </div>
    <div class="hostwork" id="hostwork-${hostId}">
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
      <b id="notsetup-title-${hostId}">New host device. Please set up using agents.</b>
      <span id="notsetup-detail-${hostId}">Registered, but nothing has been built or run on it yet.</span><br>
      <span id="notsetup-next-${hostId}">This pane fills in after setup completes.</span>
      <button class="pagebtn" id="copy-repair-${hostId}" onclick="copyRepairPrompt(${hostId})" hidden>
        Copy agent prompt
      </button>
    </div>
    <!-- Wrapped, not omitted: the ids below are written to from a dozen places, and a pane
         missing them would turn "not set up yet" into a page full of null dereferences. -->
    <div id="panebody-${hostId}">
      <div class="tags" id="tags-${hostId}"></div>
      <div class="controls" id="controls-${hostId}"></div>
      <div class="flow" id="flow-${hostId}"></div>
      <div class="mtabs" id="mtabs-${hostId}"></div>
      ${MEASURES.map(metric => mkRow(hostId, metric)).join("")}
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
          <button class="pagebtn" onclick="downloadFullLog(${hostId})">` +
            `Download full log</button>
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
    </div>
    </div>`;
  document.getElementById("panes").appendChild(el);

  const plots = {}, hists = {};
  for (const metric of MEASURES) {
    plots[metric.key] = mkPlot(`chart-${metric.key}-${hostId}`, metric.chartLabel, metric.color);
    hists[metric.key] = document.getElementById(`hist-${metric.key}-${hostId}`);
  }
  panes[hostId] = {el, plots, hists};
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
  if (pre) {
    const logText = pre._deviceLogText || "press Load log to read it from the device";
    pre.textContent = formatDeviceLog(hostId, logText);
  }
  if (when) when.textContent = "";
}

function formatDeviceLog(hostId, logText, command) {
  const exact = command || (last[hostId] || {}).last_launch_command;
  return `Device command:\n${exact || "(no application command launched in this dashboard session)"}` +
    `\n\nDevice log:\n${logText || "(empty)"}`;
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
    pre.textContent = formatDeviceLog(hostId,
      "A benchmark is capturing. The device is left alone while it measures — " +
      "stop the run, or wait for it to finish.");
    return;
  }
  // Only says "loading" on the FIRST fetch. On a refresh the old text stays put until the new one
  // arrives, so an auto-refreshing pane does not blink every five seconds.
  if (!pre.dataset.loaded) pre.textContent = "loading…";
  if (when) when.textContent = "reading…";
  try {
    const j = await apiJson("/logs", {host_id: hostId, lines});
    if (j && j.ok) {
      const rendered = formatDeviceLog(hostId, j.text || "(empty)", j.command);
      // NOTHING NEW -> NO DOM WRITE. Between runs the journal does not move, so an auto-refresh
      // would otherwise replace a few thousand lines of identical text every 5 s and force a full
      // relayout of the pane for no change at all. This is the common case, not the rare one.
      if (pre.dataset.loaded && pre.textContent === rendered) {
        if (when) when.textContent = new Date().toLocaleTimeString() + " · unchanged";
        return;
      }
      // Was the view pinned to the bottom before this repaint? If so, keep it there -- that is
      // what "follow the log" means. If the user has scrolled up to read something, leave them
      // where they are; yanking them back is the thing that makes a live log unusable.
      const atBottom = pre.scrollHeight - pre.scrollTop - pre.clientHeight < 40;
      pre._deviceLogText = j.text || "(empty)";
      pre.textContent = rendered;
      pre.dataset.loaded = "1";
      if (atBottom) pre.scrollTop = pre.scrollHeight;
      if (when) when.textContent = new Date().toLocaleTimeString();
    } else {
      pre.textContent = formatDeviceLog(hostId, (j && j.error) || "could not read the log",
                                        j && j.command);
      if (when) when.textContent = "failed";
    }
  } catch (e) {
    pre.textContent = formatDeviceLog(hostId,
      (e && e.message) ? e.message : "could not read the log");
    if (when) when.textContent = "failed";
  }
}

async function downloadFullLog(hostId) {
  if (benchRunning()) {
    toast("Log download unavailable", "Wait for the benchmark to finish first.");
    return;
  }
  const headers = {"Accept": "application/octet-stream", "Content-Type": "application/json"};
  const token = sessionToken();
  if (token) headers["X-Determinism-Token"] = token;
  try {
    const response = await fetch("/logs/download", {
      method: "POST", headers, body: JSON.stringify({host_id: hostId})
    });
    if (!response.ok) {
      let message = `log download failed (${response.status})`;
      try { message = (await response.json()).error || message; } catch (_) {}
      throw new Error(message);
    }
    const blob = await response.blob();
    const disposition = response.headers.get("Content-Disposition") || "";
    const match = disposition.match(/filename="([A-Za-z0-9_.-]+)"/);
    const filename = match ? match[1] : `determinism-lab-host-${hostId}.log`;
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = filename;
    document.body.appendChild(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 0);
    toast("Full log downloaded", filename);
  } catch (err) {
    toast("Log download failed", err.message || String(err));
  }
}
