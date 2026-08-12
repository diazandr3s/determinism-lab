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
// Register the CONFIG CURRENTLY STAGED IN THE CONTROLS above — not what is running. That is the
// point: you dial in a configuration, register it, dial in the next, and the queue becomes the
// matrix. It works whether or not the app is running, and it does not disturb a run in progress.
function registerExperiment(hostId) {
  const u = ui[hostId], f = bform(hostId);
  const d = u.desired;
  if (isArtifactObserverMode(hostId)) {
    toast("Observe-only application", ARTIFACT_OBSERVER_EXPLANATION);
    return;
  }
  const ks = [];
  if (d.greenctx) ks.push("k3");
  const config = {application_id: d.application_id, load: !!d.load,
                  show_camera: !!d.cam, show_depth: !!d.depth,
                  knobs: ks.join(","), distributed: !!d.distributed, mps: !!d.mps,
                  scheduling: cloneConfig(d.scheduling || defaultScheduling(!!d.rtos, !!d.pin)),
                  graphical_desktop: d.graphical_desktop !== false,
                  kernel: d.kernel || "roi", bodies: d.bodies || 65536,
                  critical_sms: d.critical_sms, ai_size: d.ai_size || 714,
                  ai_model: d.ai_model || DEFAULT_AI_MODEL,
                  // INGEST SETTINGS, captured so two points can differ by transport or capture
                  // resolution alone. Each host still STORES its own default -- capturing them
                  // here is what lets a point replay as recorded rather than as the host happens
                  // to be set today.
                  //
                  // `source` included, and it is the one that mattered most. It used to be read
                  // from the registry at launch time, so registering a synthetic point and later
                  // switching the host to the sensor bridge meant that point measured the BRIDGE
                  // while its label, its config column and its exported row all said synthetic.
                  // Silently wrong, which is the worst kind.
                  source: d.source,
                  transport: d.transport, hsb_digital_gain: d.hsb_digital_gain,
                  sim_transport: d.sim_transport,
                  sim_width: d.sim_width, sim_height: d.sim_height,
                  sim_bytes: d.sim_bytes ?? 0, sim_fps: d.sim_fps || 60,
                  sim_chunk: d.sim_chunk,
                  video_format: d.video_format, video_width: d.video_width,
                  video_height: d.video_height, video_fps: d.video_fps,
                  // Carried for the label and the exported table, not for the launcher.
                  greenctx: !!d.greenctx,
                  cam: !!d.cam, depth: !!d.depth};
  // The device's name is NOT baked in here -- see expLabel(), which prepends it at render time
  // from the registry. Storing it would freeze the name as it was on the day you registered, so a
  // rename in Settings would leave a table half-labelled with the old one, and every point queued
  // before this feature existed would stay anonymous forever.
  // Repeats and samples take their defaults (1, and the server's 2000). Both are editable on the
  // Experiments page, which is where you are when you actually want to change them.
  /*
   * SAY SOMETHING HAPPENED -- and say WHAT.
   *
   * Registering used to have no feedback at all: the queue moved to the Experiments page, so the
   * only visible change was a counter incrementing on the next stream tick, in a pill nobody was
   * looking at. A button that appears to do nothing gets pressed twice, and this one silently
   * queues bench minutes each time.
   *
   * The in-place signals below (button label, counter flash, label box emptying) were the first
   * attempt and were still missed, for a reason worth naming: they all appear where the pointer
   * already is, describing a change you cannot see, on a page you are not on. So the toast is the
   * one that carries the message -- it is fixed to the viewport, it NAMES the configuration that
   * was captured, and it offers to take you to the table it landed in.
   *
   * Naming the configuration also catches this action's one real mistake: registering the config
   * you staged a minute ago instead of the one you just changed. Nothing else in the UI can tell
   * you that happened.
   *
   * The label comes back from the SERVER, not from `f.label` -- left blank the server generates
   * one from the config, and echoing the empty string would confirm a name that is not the row's.
   */
  const registration = {
    action: "register", config, label: f.label, repeats: 1, samples: 2000,
    graphics_expected: d.graphical_desktop !== false
  };
  benchPost(hostId, registration)
    .then(res => {
      const name = (res && res.experiment && res.experiment.label) || f.label || "experiment";
      toast(`Registered on ${hostName(hostId)}`, name + " · " + describeCfg(config),
            {label: "View in Experiments", run: () => showPage("experiments")});
      const btn = document.getElementById(`regbtn-${hostId}`);
      if (btn) {
        btn.classList.add("ok");
        btn.textContent = "Registered ✓";
        clearTimeout(btn._t);
        btn._t = setTimeout(() => {
          btn.classList.remove("ok");
          btn.textContent = "Register Experiment";
        }, 1200);
      }
      const pill = document.getElementById(`regcount-${hostId}`);
      if (pill) {
        pill.classList.remove("bump");
        void pill.offsetWidth;
        pill.classList.add("bump");
      }
      f.label = "";
      const el = document.getElementById(`blabel-${hostId}`);
      if (el) el.value = "";
    })
    .catch(err => toast("Registration failed", err.message || String(err)));
}

function refreshBench(hostId) {
  const h = last[hostId], p = panes[hostId];
  if (!h || !p) return;
  const b = h.bench || {queue: [], results: [], run: null};
  const f = bform(hostId);
  // A run covers every device's queue, but only the machine currently being measured carries it in
  // its snapshot -- so "is a benchmark running" has to be asked of the whole lab.
  const active = Object.values(last).some(x => x && x.bench && x.bench.run && x.bench.run.active);
  const n = b.queue.length;
  const observeOnly = isArtifactObserverMode(hostId);
  // Repaint key. Without it this row would be replaced 15 times a second and the inputs would be
  // untypeable -- the same failure that once made the measurement tabs unclickable.
  const key = [n, active, activeHost, ui[hostId].desired.application_id, observeOnly].join("~");
  if (p.lastBenchKey === key) return;
  p.lastBenchKey = key;

  // Registration belongs to the built-in launcher. A disabled copy plus an editable label still
  // looked like a custom-app action, so the observer view omits the whole reference form.
  if (observeOnly) {
    document.getElementById(`bench-${hostId}`).innerHTML = "";
    return;
  }

  // ONE row, and only the parts that are a CHOICE. Repeats and samples default to 1 and 2000 and
  // are almost never changed at registration time -- when they do need changing it is after
  // seeing the queue, which is where they are now editable. Two boxes carrying their own defaults
  // on every host tab was three-quarters of this row for a quarter of its use.
  //
  // Register comes FIRST: it is the verb, and the two things after it describe what it will
  // capture. What gets registered is the configuration STAGED IN THE CONTROLS ABOVE, which is why
  // this row is here at all and not on the Experiments page with the rest of the queue.
  document.getElementById(`bench-${hostId}`).innerHTML =
    `<span class="benchgroup">` +
      `<button class="btn tip" id="regbtn-${hostId}" ` +
        `${active ? "disabled" : ""} ` +
        `onclick="registerExperiment(${hostId})" ` +
        `data-tip="Register an experiment under current setting. Registered experiments can be ` +
        `found in Experiments page.">Register Experiment</button>` +
      `<span class="expcount tip" id="regcount-${hostId}" data-tip="` +
        `How many experiments are registered for this device. They are listed, editable and runnable ` +
        `on the Experiments page.">${n} registered</span>` +
      `<input class="txt benchlabel" id="blabel-${hostId}" placeholder="label (optional)" ` +
        `value="${esc(f.label)}" oninput="setBench(${hostId},'label',this.value)" ` +
        `title="Names this point in the Registered Experiments table. Left blank, one is ` +
        `generated from the configuration.">` +
    `</span>`;
}

function esc(s) {
  return String(s ?? "").replace(/&/g, "&amp;").replace(/</g, "&lt;")
    .replace(/>/g, "&gt;").replace(/"/g, "&quot;");
}

// Live GPU duty cycle for the measurement GPU, sampled by the aggregator every 5 s. This is the
// direct answer to "is the AI workload actually loading the GPU?" — it is how we found that the
// antagonist only reaches ~10% because it is frame-rate limited.
// Which MACHINE this is, as opposed to which GPU is in it.
//
// The tab says whatever the host has been named -- and once names are editable, a tab reading
// "bench-3" tells you nothing about what the numbers mean. Device family does: an SM count, a
// green-context granularity and a frame budget all follow from it, and "why is the Mini slower"
// is not a sensible question until you can see that it IS a Mini.
//
// Served by the aggregator (platform_profile.py), not derived in the browser, so it stays in step
// with the geometry the same profile supplies.
function deviceFamilyChip(hostId) {
  const p = profileOf(hostId);
  if (!p || !p.device_family) return "";
  // An unrecognised platform is shown as such rather than dressed up. It is a real state with
  // real consequences (K3 off, conservative sizing) and hiding it would leave someone wondering
  // why the green-context control is missing on a machine that plainly has a GPU.
  const unknown = p.known_family === false;
  const tip = "Device family";
  return `<span class="devfamchip tip${unknown ? " unknownfam" : ""}" data-tip="${esc(tip)}">` +
    `${esc(p.device_family)}${unknown ? " ?" : ""}</span>`;
}

function gpuLoadHtml(h) {
  // One inventory readout PER GPU. Presence and utilization are useful facts, but do not establish
  // that GDM, a display server, a remote desktop, or a viewer has been routed to either device.
  const gpus = h.gpus || [];
  if (!gpus.length) {
    const g = h.gpu_load || {};
    if (g.util === undefined) return "";
    return gpuChip("GPU", g, "");
  }
  const measured = measuredGpuIndex(+h.__hostId);
  return gpus.map(g => {
    // Short label: the marketing names are far too long for a header chip.
    const short = /thor/i.test(g.name) ? "iGPU" : /gb10/i.test(g.name) ? "GB10" : "dGPU";
    const isMeasured = measured === undefined || g.index === measured;
    return gpuChip(short, g, g.name, isMeasured);
  }).join("") + clockChip(h.clocks);
}

// Source to Memory crosses FPGA PTP and host realtime domains on HSB. This pill reports
// clock-rate evidence only. Even perfect rate/offset evidence cannot establish the exact receiver
// event represented by t1, so the HSB metric remains an experimental timestamp observation.
function bridgeChip(h) {
  if (!h.transport_available) return "";          // V4L2 has no source-side t0
  if ((h.source || "").toLowerCase() === "sim") {
    return `<span class="gpuload tip" data-tip="` +
      `Synthetic source and receiver timestamps share one host clock; this is not sensor latency.` +
      `"><span class="lbl">CLOCK</span> same anchor</span>`;
  }
  const c = h.clock || {};
  if (!c.span_s) return "";
  if (!c.ready) {
    return `<span class="gpuload tip" data-tip="` +
      `Estimating host-to-bridge clock drift; ${Math.round(c.span_s)} of ${c.needs_s || 600} seconds collected.` +
      `"><span class="lbl">CLOCK</span> measuring… ${Math.round(c.span_s)}/${c.needs_s || 600} s</span>`;
  }
  const ppm = c.ppm, perDay = c.ms_per_day;
  // 0.05 ppm is ~4 ms/day — below the point where drift can be confused with a real change in a
  // measurement anyone reads off this dashboard.
  const bad = Math.abs(ppm) >= 0.05;
  const tip = bad
    ? `Host and bridge clocks differ by ${ppm > 0 ? "+" : ""}${ppm} ppm; HSB Source to Memory remains experimental.`
    : `Host and bridge clock drift is ${ppm > 0 ? "+" : ""}${ppm} ppm; HSB Source to Memory remains experimental.`;
  return `<span class="gpuload tip${bad ? " clkbad" : ""}" data-tip="${tip}">` +
    `<span class="lbl">CLOCK DRIFT</span> ${ppm > 0 ? "+" : ""}${ppm} ppm` +
    (bad ? ` · ${perDay > 0 ? "+" : ""}${perDay} ms/day` : ``) + `</span>`;
}

// Clock-lock state of the MEASUREMENT GPU, beside its utilisation.
//
// This is here because an unlocked GPU quietly invalidates every comparison: the governor moves
// clock with load and temperature, so an A/B can be measuring a clock difference rather than the
// change under test. And the locks are RUNTIME-ONLY -- a reboot returns a machine to its
// governor with nothing else on screen to say so. Worth a permanent readout rather than
// something you remember to check.
function clockChip(c) {
  if (!c) return "";
  const attestation = c.attestation || {};
  const targetSm = attestation.target_sm_mhz;
  const targetMem = attestation.target_mem_mhz;
  const evidence = c.evidence_status || "not_probed";
  const tip = c.locked
    ? `Measurement GPU clock lock is verified for this boot; thermal or power throttling can still occur.`
    : `Measurement GPU clock lock is unverified (${evidence}), so comparisons may include clock variation.`;
  const body = c.locked
    ? [targetSm !== null && targetSm !== undefined ? `TARGET SM ${targetSm} MHz` : "VERIFIED",
       targetMem !== null && targetMem !== undefined
         ? `TARGET MEM ${targetMem} MHz` : null].filter(Boolean).join(" · ")
    : "UNVERIFIED";
  return `<span class="gpuload tip${c.locked ? "" : " clkbad"}" data-tip="${tip}">` +
    `<span class="lbl">${c.locked ? "LOCK VERIFIED" : "CLOCKS"}</span> ${body}</span>`;
}

function gpuChip(label, g, fullName, isMeasured) {
  const heavy = g.util >= 60;
  const name = fullName ? `${fullName}: ` : "";
  const tip = isMeasured === false
    ? `${name}secondary GPU utilization and power, sampled every 5 seconds; this does not prove desktop isolation.`
    : `${name}measurement GPU utilization and power, sampled every 5 seconds; this does not prove desktop isolation.`;
  return `<span class="gpuload tip${heavy ? " hot" : ""}${isMeasured === false ? " dimgpu" : ""}" ` +
    `data-tip="${esc(tip)}">` +
    `<span class="lbl">${esc(label)}</span> ${Number(g.util) || 0}%` +
    (g.power === undefined ? ``
      : g.power_max === undefined ? ` · ${g.power} W`   // Tegra/GB10 expose no power cap
      : ` · ${g.power}/${g.power_max} W`) +
    `</span>`;
}

// dirty = the buttons show a config that isn't what the running pipeline was last started with.
//
// EVERY key that ctl() sends has to appear here, which is why this is a list rather than a
// hand-written chain of comparisons. The chain had drifted: the ingest settings and the source were
// staged, and changing either mid-run left the pane insisting nothing had changed -- so the one
// warning that tells you a restart is needed stayed silent for the two settings most likely to
// need one. A list next to the payload is checkable at a glance; a chain is not.
const DIRTY_KEYS = [
  "load", "cam", "depth", "application_id", "distributed", "mps",
  "graphical_desktop",
  "greenctx", "critical_sms",
  "kernel", "bodies", "ai_size", "ai_model",
  // Ingest. `source` is registry-owned and re-seeded from the payload on every tick (see the
  // pane's per-tick sync) -- it is compared here because what MATTERS is whether the running
  // pipeline was started with it, and that is exactly what `applied` remembers.
  "source", "transport", "hsb_digital_gain",
  "sim_transport", "sim_width", "sim_height", "sim_bytes", "sim_fps", "sim_chunk",
  "video_format", "video_width", "video_height", "video_fps",
];

function isDirty(u) {
  return DIRTY_KEYS.some(k => u.desired[k] !== u.applied[k]) ||
    JSON.stringify(u.desired.scheduling) !== JSON.stringify(u.applied.scheduling);
}

// Remember which control sections are expanded. Deliberately does NOT call refresh(): the
// <details> element has already toggled itself, and re-rendering here would fight it.
function setSection(hostId, key, open) {
  const u = ui[hostId];
  if (u) (u.sections || (u.sections = {}))[key] = open;
}

function parseCpuSetInput(value) {
  const cpus = [];
  for (const item of String(value).split(",").map(x => x.trim()).filter(Boolean)) {
    const match = item.match(/^(\d+)(?:-(\d+))?$/);
    if (!match) return null;
    const first = +match[1], last = match[2] === undefined ? first : +match[2];
    if (last < first || last > 65535 || cpus.length + last - first + 1 > 256) return null;
    for (let cpu = first; cpu <= last; cpu++) {
      if (cpus.includes(cpu)) return null;
      cpus.push(cpu);
    }
  }
  return cpus.sort((a, b) => a - b);
}

function setPmQos(hostId, value) {
  if (value === "") return;
  ui[hostId].desired.scheduling.pm_qos_latency_us = Math.min(1000000, Math.max(0, +value || 0));
  refresh(hostId);
}

function setPmQosMode(hostId, value) {
  const scheduling = ui[hostId].desired.scheduling;
  scheduling.pm_qos_latency_us = value === "off" ? null : 0;
  refresh(hostId);
}

function setSchedulerPreset(hostId, value) {
  const scheduling = ui[hostId].desired.scheduling;
  const base = defaultScheduling();
  scheduling.scheduler = value === "greedy"
    ? {type: "greedy", greedy: {check_recession_period_ms: 0}}
    : cloneConfig(base.scheduler);
  scheduling.dispatcher = cloneConfig(base.dispatcher);
  // Greedy cannot express dispatcher or operator-pool controls. Returning to either standard
  // scheduler preset clears those axes so the staged request always remains valid.
  scheduling.roles = cloneConfig(base.roles);
  refresh(hostId);
}

function setOperatorPreset(hostId) {
  const desired = ui[hostId].desired;
  if (!caps(hostId).rt) {
    toast("Operator preset unavailable", "This device has no verified PREEMPT_RT kernel.");
    return;
  }
  const preset = operatorPresetConfig();
  if (operatorPresetActive(desired.scheduling)) {
    const base = defaultScheduling();
    desired.scheduling.dispatcher = cloneConfig(base.dispatcher);
    desired.scheduling.roles = cloneConfig(base.roles);
    desired.scheduling.branch_flow = cloneConfig(base.branch_flow);
  } else {
    desired.scheduling.scheduler = cloneConfig(defaultScheduling().scheduler);
    desired.scheduling.dispatcher = cloneConfig(preset.dispatcher);
    desired.scheduling.roles = cloneConfig(preset.roles);
    desired.scheduling.branch_flow = cloneConfig(preset.branch_flow);
  }
  refresh(hostId);
}

// Critical-kernel selection + its dial. Both are sticky config: they stage into `desired` and
// apply on Start/Restart, like every other pipeline setting.
function setAiSize(hostId, value) {
  ui[hostId].desired.ai_size = +value;
  refresh(hostId);
}

function setApplication(hostId, value) {
  const app = applicationById(value);
  if (!app) {
    toast("Application unavailable", `Unknown catalog application: ${value}`);
    return;
  }
  const u = ui[hostId];
  const d = u.desired;
  // An untrusted invalid artifact can force the observer view without supplying an application ID.
  // A deliberate catalog selection dismisses that one artifact; the stable observation key keeps
  // subsequent stream ticks from snapping the user back, while a new run will surface again.
  u.forceArtifactObservation = false;
  if (app.id === "critical-path" || app.id === "critical-path-distributed") {
    const standard = applicationForTopology(!!d.distributed);
    d.application_id = (standard || app).id;
  } else {
    d.application_id = app.id;
    d.distributed = app.topology === "distributed";
  }
  refresh(hostId);
}

// Model choice is sticky config like resolution: it stages into `desired` and applies on the
// next Start/Restart, because swapping the engine means reloading it.
//
// This is also the on/off control -- "off" is an entry in the same list. Selecting a model keeps
// the last choice in `ai_model` even while off, so turning the antagonist back on restores what
// you had rather than snapping to a default.
function setAiModel(hostId, value) {
  const d = ui[hostId].desired;
  if (value === "off") {
    d.load = false;
    d.depth = false;   // the depth view is rendered from this branch's output
  } else {
    d.load = true;
    d.ai_model = value;
  }
  refresh(hostId);
}

// Where the slider starts for a given kernel. ROI Mean is flat across the whole SM range (0.45–0.52
// ms from 16 to 141 SMs), so the host's default is genuinely free there and leaves the most for the
// antagonist, which is what the demo is about. N-Body has a measured floor instead; see
// AGENTS.md's platform extension contract and platform_profile.py.
function defaultSms(hostId, kernel) {
  const prof = profileOf(hostId);
  const geom = geomOf(hostId);
  const base = (geom && geom.default_critical) ?? 16;
  const want = kernel === "nbody" ? ((prof && prof.nbody_critical_sms) ?? base) : base;
  if (!geom) return want;
  return clampSms(hostId, want);
}

function clampExactSms(hostId, v) {
  const geom = geomOf(hostId);
  if (!geom) return v;
  let n = Number.isFinite(+v) ? Math.round(+v) : geom.default_critical;
  return Math.min(Math.max(n, 1), geom.total - 1);
}

function clampSms(hostId, v) {
  const geom = geomOf(hostId);
  if (!geom) return v;
  let n = Number.isFinite(+v) ? +v : geom.step * Math.max(1, Math.round(16 / geom.step));
  n = Math.round(n / geom.step) * geom.step;
  return Math.min(Math.max(n, geom.min), geom.total - geom.step);
}

function updateInlineSms(hostId, exact) {
  const geom = geomOf(hostId);
  const slider = document.getElementById(`sms-slider-${hostId}`);
  const input = document.getElementById(`sms-input-${hostId}`);
  const critical = document.getElementById(`sms-lbl-${hostId}`);
  const rest = document.getElementById(`sms-rest-${hostId}`);
  if (slider) slider.value = clampSms(hostId, exact);
  if (input) input.value = exact;
  if (critical) critical.textContent = exact;
  if (rest && geom) rest.textContent = geom.total - exact;
}

function setSmsInline(hostId, value, commit) {
  const exact = clampSms(hostId, value);
  ui[hostId].smsTouched = true;
  ui[hostId].desired.critical_sms = exact;
  updateInlineSms(hostId, exact);
  if (commit) refresh(hostId);
}

function setSmsExactInline(hostId, value) {
  const exact = clampExactSms(hostId, value);
  ui[hostId].smsTouched = true;
  ui[hostId].desired.critical_sms = exact;
  updateInlineSms(hostId, exact);
  refresh(hostId);
}

function setKernel(hostId, value) {
  const u = ui[hostId];
  u.desired.kernel = value;
  // The right SM split is a property of the kernel, so it follows the kernel — unless the slider
  // has been moved by hand, in which case that choice wins. Without this the default would only
  // ever apply to whatever kernel happened to be selected at page load, which is the same class
  // of bug as a per-host constant: correct once, then quietly wrong.
  if (!u.smsTouched) u.desired.critical_sms = defaultSms(hostId, value);
  refresh(hostId);
}

// live=false while dragging (update the label only, so the slider keeps focus); live=true on
// release, which re-renders and lights up Restart.
function setBodies(hostId, value, commit) {
  ui[hostId].desired.bodies = +value;
  const lbl = document.getElementById(`bodies-lbl-${hostId}`);
  if (lbl) lbl.textContent = fmtK(+value);
  if (commit) refresh(hostId);
}

// A toggle flips the desired bit ONLY — it never restarts the pipeline (uniform whether the
// pipeline is running or not). The change is applied later via Start/Restart. Depth map implies
// AI Workload; turning AI Workload off also drops Depth map (depth comes from the AI branch).
function toggle(hostId, which) {
  const d = ui[hostId].desired;
  // No "load" case: the AI workload is chosen from the model dropdown, where "off" is one of
  // the options. See setAiModel.
  if (which === "cam")      { d.cam = !d.cam; }
  if (which === "depth")    { d.depth = !d.depth; if (d.depth) d.load = true; }
  if (which === "distributed") {
    d.distributed = !d.distributed;
    const standard = applicationForTopology(d.distributed);
    if (standard) d.application_id = standard.id;
  }
  if (which === "rtos")     { d.rtos = !d.rtos; }
  if (which === "pin")      { d.pin = !d.pin; }
  if (which === "greenctx") { d.greenctx = !d.greenctx; }
  if (which === "graphical_desktop") {
    d.graphical_desktop = !d.graphical_desktop;
    if (!d.graphical_desktop) { d.cam = false; d.depth = false; }
  }
  // "igpu" is a disabled placeholder — not toggleable yet.
  if (which === "mps")         { d.mps = !d.mps; }
  refresh(hostId);
}

function setTopology(hostId, distributed) {
  const d = ui[hostId].desired;
  d.distributed = !!distributed;
  const standard = applicationForTopology(d.distributed);
  if (standard) d.application_id = standard.id;
  refresh(hostId);
}

// Apply the desired config: Start when offline, Restart when running. Sets applied = desired so
// the config is no longer "dirty". load/cam/depth + the determinism knobs (K1+K2, Green Context)
// and the selected application topology are all sent through the same validated request.
async function apply(hostId) {
  const u = ui[hostId], h = last[hostId] || {};
  if (isArtifactObserverMode(hostId)) {
    toast("Observe-only application", ARTIFACT_OBSERVER_EXPLANATION);
    return;
  }
  const running = ["live", "starting", "restarting"].includes(displayStatus(hostId, h));
  u.runFailure = null;
  u.pendingStop = false;
  u.pendingStart = true; u.pendingIsRestart = running;
  u.pendingSince = Date.now(); u.runIdAtClick = h.run_id ?? null;
  refresh(hostId);
  try {
    await ctl(hostId, running ? "restart" : "start", u.desired);
    u.applied = cloneConfig(u.desired);
  } catch (err) {
    u.pendingStart = false;
    const reason = err.message || String(err);
    if (isDeviceReservationError(err)) {
      u.runFailure = null;
      reportUiActionError("Run failed", err);
    } else if (err.payload && err.payload.repair_required) {
      u.runFailure = reason;
      u.repairPrompt = err.payload.repair_prompt || "";
      toast("Repair required", reason,
            u.repairPrompt ? {label: "Copy agent prompt", run: () => copyRepairPrompt(hostId)}
                           : null);
    } else {
      u.runFailure = `${reason} Check Logs for details.`;
      toast("Run failed", u.runFailure);
    }
  }
  refresh(hostId);
}

async function copyRepairPrompt(hostId) {
  const prof = profileOf(hostId) || {};
  const prompt = (ui[hostId] || {}).repairPrompt ||
                 ((prof.readiness || {}).repair_prompt || "");
  if (!prompt) return;
  try {
    await navigator.clipboard.writeText(prompt);
    toast("Agent prompt copied", prompt);
  } catch (_) {
    toast("Repair prompt", prompt);
  }
}

async function stop(hostId) {
  const u = ui[hostId];
  const observedApplicationId = (last[hostId] || {}).application_id;
  if (isArtifactObserverMode(hostId) ||
      isArtifactObserverApplication(observedApplicationId)) {
    toast("Observe-only application", ARTIFACT_OBSERVER_EXPLANATION);
    return;
  }
  u.pendingStart = false;
  u.runFailure = null;
  u.pendingStop = true; u.stopSince = Date.now();
  refresh(hostId);
  try { await ctl(hostId, "stop", u.desired); }
  catch (err) {
    u.pendingStop = false;
    reportUiActionError("Stop failed", err);
    refresh(hostId);
  }
}

function ctl(hostId, action, d) {
  // Determinism knobs: the merged "Real-Time CPU" button is K1+K2; Green Context is K3. Sent as
  // a comma list the aggregator forwards to run_app as KNOBS -> --knobs. `distributed` selects the
  // critical_path_distributed two-process build instead of critical_path (aggregator -> DISTRIBUTED).
  const ks = [];
  if (d.greenctx) ks.push("k3");  // green-context SM partition
  return apiJson("/control", {host_id: hostId, action, application_id: d.application_id,
                          load: !!d.load,
                          show_camera: !!d.cam, show_depth: !!d.depth,
                          knobs: ks.join(","), distributed: !!d.distributed, mps: !!d.mps,
                          scheduling: cloneConfig(d.scheduling || defaultScheduling(!!d.rtos, !!d.pin)),
                          graphical_desktop: d.graphical_desktop !== false,
                          kernel: d.kernel || "roi", bodies: d.bodies || 65536,
                          critical_sms: d.critical_sms,
                          ai_size: d.ai_size || 714,
                          ai_model: d.ai_model || DEFAULT_AI_MODEL,
                          // INGEST SETTINGS. These were staged but never sent: pressing Run applied
                          // the REGISTRY's transport and capture resolution while the panel
                          // showed the staged ones, so a dial could be changed, Run pressed, and
                          // the run would quietly ignore it. Registering an experiment always
                          // carried them (see registerExperiment), which is why the benchmark
                          // path was right and the manual one was not. Same keys, same server
                          // validation -- control.py's dial() reads body first, registry second.
                          source: d.source,
                          transport: d.transport,
                          hsb_digital_gain: d.hsb_digital_gain,
                          sim_transport: d.sim_transport,
                          sim_width: d.sim_width, sim_height: d.sim_height,
                          sim_bytes: d.sim_bytes ?? 0, sim_fps: d.sim_fps || 60,
                          sim_chunk: d.sim_chunk,
                          video_format: d.video_format, video_width: d.video_width,
                          video_height: d.video_height, video_fps: d.video_fps});
}

function connect() {
  const es = new EventSource("/stream");
  es.onmessage = e => render(JSON.parse(e.data));
  es.onerror = () => { es.close(); setTimeout(connect, 1000); };
}
// Restore the page from the URL before the first payload lands, so a reload does not flash Hosts
// on its way to wherever you actually were.
showPage(location.hash.slice(1) || "home");
connect();
