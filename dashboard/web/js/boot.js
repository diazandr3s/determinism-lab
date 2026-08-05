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
  const ks = [];
  if (d.rtos) ks.push("k1");
  if (d.pin) ks.push("k2");
  if (d.greenctx) ks.push("k3");
  const config = {load: !!d.load, show_camera: !!d.cam, show_depth: !!d.depth,
                  knobs: ks.join(","), distributed: !!d.distributed, mps: !!d.mps,
                  kernel: d.kernel || "roi", bodies: d.bodies || 65536,
                  critical_sms: d.critical_sms, ai_size: d.ai_size || 714,
                  ai_model: d.ai_model || "DA3-BASE",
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
                  sim_chunk: d.sim_chunk,
                  video_format: d.video_format, video_width: d.video_width,
                  video_height: d.video_height, video_fps: d.video_fps,
                  // Carried for the label and the exported table, not for the launcher.
                  rtos: !!d.rtos, pin: !!d.pin, greenctx: !!d.greenctx,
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
  benchPost(hostId, {action: "register", config, label: f.label, repeats: 1, samples: 0})
    .then(r => (r && r.json ? r.json() : null))
    .then(res => {
      const name = (res && res.experiment && res.experiment.label) || f.label || "experiment";
      toast(`Registered on ${hostName(hostId)}`, name + " · " + describeCfg(config),
            {label: "View in Experiments", run: () => showPage("experiments")});
    })
    .catch(() => {});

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
    // Re-trigger the animation on a rapid second press: without the reflow the class is already
    // there and nothing replays, so registering twice quickly would flash once.
    pill.classList.remove("bump");
    void pill.offsetWidth;
    pill.classList.add("bump");
  }

  f.label = "";
  const el = document.getElementById(`blabel-${hostId}`);
  if (el) el.value = "";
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
  // Repaint key. Without it this row would be replaced 15 times a second and the inputs would be
  // untypeable -- the same failure that once made the measurement tabs unclickable.
  const key = [n, active, activeHost].join("~");
  if (p.lastBenchKey === key) return;
  p.lastBenchKey = key;

  const dflt = b.default_samples ?? 2000;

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
      `<button class="btn tip" id="regbtn-${hostId}" ${active ? "disabled" : ""} ` +
        `onclick="registerExperiment(${hostId})" ` +
        `data-tip="Adds the configuration currently staged in the controls above — not what is ` +
        `running. Dial in a configuration, register it, change one thing, register again: the ` +
        `queue becomes your matrix.&#10;` +
        `Runs ${dflt} samples once by default; change either on the Experiments page.&#10;` +
        `Registering never disturbs a run in progress.">Register Experiment</button>` +
      `<span class="expcount tip" id="regcount-${hostId}" data-tip="` +
        `How many points are registered for THIS device. They are listed, editable and runnable ` +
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
  const tip = unknown
    ? `This platform is not one we have measured numbers for.&#10;` +
      `It runs with K3 (green context) OFF and conservative workload sizing, because guessing an ` +
      `SM geometry does not fail politely -- an unrealizable split dies at graph activation.&#10;` +
      `Set its family in Settings if you know it.`
    : `Device family, identified from the board itself.&#10;` +
      `This is the ARCHITECTURE, not the name you gave the machine: the SM count, the ` +
      `green-context step size, the engine build and a realistic frame budget all follow from it.` +
      (p.reported_product ? `&#10;The board reports itself as: ${p.reported_product}` : ``);
  return `<span class="devfamchip tip${unknown ? " unknownfam" : ""}" data-tip="${tip}">` +
    `${p.device_family}${unknown ? " ?" : ""}</span>`;
}

function gpuLoadHtml(h) {
  // One readout PER GPU. The T7000 has two (Thor iGPU + RTX PRO 6000) and a single anonymous
  // "GPU" figure hid that completely -- which matters, because the iGPU-graphics plan depends on
  // there being a second device to move rendering onto. Hovering names the device.
  const gpus = h.gpus || [];
  if (!gpus.length) {
    const g = h.gpu_load || {};
    if (g.util === undefined) return "";
    return gpuChip("GPU", g, "");
  }
  const measured = MEASURED_GPU_INDEX[+h.__hostId] ;
  return gpus.map(g => {
    // Short label: the marketing names are far too long for a header chip.
    const short = /thor/i.test(g.name) ? "iGPU" : /gb10/i.test(g.name) ? "GB10" : "dGPU";
    const isMeasured = measured === undefined || g.index === measured;
    return gpuChip(short, g, g.name, isMeasured);
  }).join("") + clockChip(h.clocks);
}

// Photon→memory subtracts an FPGA timestamp from a host timestamp, so it is a latency only while
// the two clocks agree. They are aligned once at startup and nothing keeps them aligned, and two
// free-running crystals differ by parts per million — 1 ppm being 86 ms PER DAY of latency that is
// not there. This bench measures 0.36–2.6 ppm, which is what made photon→memory read 330 ms while
// the sensor bridge was behaving perfectly.
//
// So the honest thing to put on screen is not the span, it is the CLOCK. This pill reports the
// measured rate difference and what it costs per day, and it lives in the Photon→Memory row's
// header — that is the only span it can corrupt. It used to sit in the status strip beside GPU
// utilisation and clock lock, where it read as a statement about the whole machine; frame prep,
// critical compute and the AI branch are single-clock-domain differences and are unaffected, so
// up there it implicated three rows it has nothing to do with. All four rows are on screen at
// once, so nothing is hidden by moving it down.
//
// This replaced a "SENSOR BRIDGE IS BUFFERING — power cycle it" warning. The advice worked (a
// power cycle re-syncs the clocks) but the explanation was wrong, and wrong explanations send
// people hunting queues that do not exist. See docs/findings/clock_drift_not_bridge_backlog.md.
function bridgeChip(h) {
  if (!h.transport_available) return "";          // webcam path has no bridge timestamp
  // The synthetic path stamps t0 and t1 from the SAME clock, so there is no rate difference to
  // report -- the estimator would spend ten minutes converging on +0.000 ppm and then display a
  // pill about a sensor bridge that is not attached. Say the useful thing instead.
  if ((h.source || "").toLowerCase() === "sim") {
    return `<span class="gpuload tip" data-tip="` +
      `Synthetic frames: t0 and t1 are taken from the SAME clock, so photon→memory here is a ` +
      `real elapsed time with no drift term in it.&#10;` +
      `That is not true of any other front-end. The sensor bridge stamps t0 on the FPGA and the ` +
      `host stamps t1, and two free-running crystals differ by parts per million — 1 ppm being ` +
      `86 ms PER DAY of latency that is not there.&#10;` +
      `So this path is also the control case for that argument: whatever photon→memory reads ` +
      `here, none of it is clock error.` +
      `"><span class="lbl">CLOCK</span> single domain</span>`;
  }
  const c = h.clock || {};
  if (!c.span_s) return "";
  if (!c.ready) {
    return `<span class="gpuload tip" data-tip="` +
      `Measuring how fast this host's clock runs relative to the sensor bridge's.&#10;` +
      `The estimate is a ratio of two endpoint timestamps, so stamp jitter j over a span T shows ` +
      `up as a rate error of j/T. At two minutes that floor is ~0.8 ppm — larger than the effect ` +
      `— so it waits for ${c.needs_s || 600} s, where the floor is ~0.13 ppm.&#10;` +
      `${Math.round(c.span_s)} s so far. Until then, treat photon→memory as unverified and read ` +
      `the Readout row instead — that one cannot drift.` +
      `"><span class="lbl">CLOCK</span> measuring… ${Math.round(c.span_s)}/${c.needs_s || 600} s</span>`;
  }
  const ppm = c.ppm, perDay = c.ms_per_day;
  // 0.05 ppm is ~4 ms/day — below the point where drift can be confused with a real change in a
  // measurement anyone reads off this dashboard.
  const bad = Math.abs(ppm) >= 0.05;
  const tip = bad
    ? `HOST AND BRIDGE CLOCKS ARE RUNNING AT DIFFERENT RATES: ${ppm > 0 ? "+" : ""}${ppm} ppm.&#10;` +
      `That adds ${perDay > 0 ? "+" : ""}${perDay} ms per day to photon→memory with the bridge ` +
      `behaving perfectly — ${Math.abs(c.drift_this_run_ms)} ms of it has accumulated during this ` +
      `run alone.&#10;` +
      `Photon→memory subtracts an FPGA stamp from a host stamp, so it measures elapsed time only ` +
      `while the clocks agree. They are aligned once at startup and nothing keeps them aligned.&#10;` +
      `Frame preparation, critical compute and the AI branch are UNAFFECTED — those are host-clock ` +
      `differences taken in a single clock domain.&#10;` +
      `Readout (the FPGA-only part of photon→memory) is also unaffected and is the number to ` +
      `trust. A bridge power cycle re-syncs the clocks and resets the accumulated error.`
    : `Host and bridge clocks are tracking each other (${ppm > 0 ? "+" : ""}${ppm} ppm, ` +
      `${perDay > 0 ? "+" : ""}${perDay} ms/day).&#10;` +
      `Photon→memory can be read as a latency while this holds. Measured over ${Math.round(c.span_s)} s.`;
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
  if (!c || (c.sm_mhz === null && !c.locked)) return "";   // not probed yet
  const sm = c.sm_mhz, mem = c.mem_mhz;
  const how = c.how === "devfreq"
    ? "devfreq reports min_freq == max_freq, so the governor has no range left to move within — " +
      "a hardware-level answer."
    : "No driver flag reports a clock lock on this GPU, so this reflects determinism-clocks." +
      "service being active. The clock shown is what the GPU reports right now.";
  const tip =
    (c.locked
      ? `Clocks are LOCKED — latency is not being perturbed by DVFS ramp.&#10;`
      : `Clocks are NOT LOCKED. The governor moves them with load and temperature, so numbers ` +
        `drift within a session and an A/B may be measuring a clock change rather than yours.&#10;`) +
    (sm !== null && sm !== undefined ? `GPU clock locked at ${sm} MHz&#10;` : ``) +
    (mem !== null && mem !== undefined
      ? `Memory locked at ${mem} MHz&#10;`
      : `Memory clock is not separately pinnable on this device.&#10;`) +
    how + `&#10;` +
    `Locks do not survive a reboot on their own; determinism-clocks.service re-applies them at ` +
    `boot. If this reads unlocked, run scripts/lock_gpu_clocks.sh and check that unit.`;
  const body = c.locked
    ? [sm !== null && sm !== undefined ? `SM ${sm} MHz` : null,
       mem !== null && mem !== undefined ? `MEM ${mem} MHz` : null].filter(Boolean).join(" · ")
    : "UNLOCKED";
  return `<span class="gpuload tip${c.locked ? "" : " clkbad"}" data-tip="${tip}">` +
    `<span class="lbl">${c.locked ? "LOCKED" : "CLOCKS"}</span> ${body}</span>`;
}

function gpuChip(label, g, fullName, isMeasured) {
  const heavy = g.util >= 60;
  const tip =
    (fullName ? `${fullName}&#10;` : ``) +
    (isMeasured === false
      ? `NOT the measurement device — shown so you can see what the other GPU is doing.&#10;`
      : `This is the GPU the measured pipeline runs on.&#10;`) +
    `Live duty cycle, sampled every 5 s. utilization.gpu = the fraction of time ANY kernel is ` +
    `resident. The AI workload is fed from the camera fan-out, so it runs at frame rate: raising ` +
    `its input resolution makes each inference fill more of the 16.7 ms budget, which is what ` +
    `pushes this number up.&#10;` +
    `Power is shown against the board's cap as an independent read on real work done.`;
  return `<span class="gpuload tip${heavy ? " hot" : ""}${isMeasured === false ? " dimgpu" : ""}" ` +
    `data-tip="${tip}">` +
    `<span class="lbl">${label}</span> ${g.util}%` +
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
  "load", "cam", "depth", "distributed", "mps",
  "rtos", "pin", "greenctx", "critical_sms",
  "kernel", "bodies", "ai_size", "ai_model",
  // Ingest. `source` is registry-owned and re-seeded from the payload on every tick (see the
  // pane's per-tick sync) -- it is compared here because what MATTERS is whether the running
  // pipeline was started with it, and that is exactly what `applied` remembers.
  "source", "transport", "hsb_digital_gain",
  "sim_transport", "sim_width", "sim_height", "sim_chunk",
  "video_format", "video_width", "video_height", "video_fps",
];

function isDirty(u) {
  return DIRTY_KEYS.some(k => u.desired[k] !== u.applied[k]);
}

// Remember which control sections are expanded. Deliberately does NOT call refresh(): the
// <details> element has already toggled itself, and re-rendering here would fight it.
function setSection(hostId, key, open) {
  const u = ui[hostId];
  if (u) (u.sections || (u.sections = {}))[key] = open;
}

// Critical-kernel selection + its dial. Both are sticky config: they stage into `desired` and
// apply on Start/Restart, like every other pipeline setting.
function setAiSize(hostId, value) {
  ui[hostId].desired.ai_size = +value;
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
// antagonist, which is what the demo is about. N-Body has a measured floor instead — see
// docs/findings/nbody_knee_sweep.md, and platform_profile.py for which hosts have one.
function defaultSms(hostId, kernel) {
  const prof = profileOf(hostId);
  const geom = geomOf(hostId);
  const base = (geom && geom.default_critical) ?? 16;
  const want = kernel === "nbody" ? ((prof && prof.nbody_critical_sms) ?? base) : base;
  if (!geom) return want;
  // Snapped onto the host's realizable grid, so e.g. the measured 47 lands on 48 on the dGPU's
  // 4-SM grid. Rounding UP past the floor is the safe direction; an unrealizable split does not
  // fail politely, it dies at graph activation.
  return clampSms(hostId, want);
}

function clampSms(hostId, v) {
  const geom = geomOf(hostId);
  if (!geom) return v;
  let n = Number.isFinite(+v) ? +v : geom.step * Math.max(1, Math.round(16 / geom.step));
  n = Math.round(n / geom.step) * geom.step;
  return Math.min(Math.max(n, geom.min), geom.total - geom.step);
}

function setSms(hostId, value, live) {
  const geom = geomOf(hostId);
  const n = clampSms(hostId, value);
  // Once the slider has been moved by hand, the kernel-dependent default stops applying: the
  // point of a sweep is to sit on a value the default disagrees with, and having it snap back
  // when you change kernel would make that impossible.
  ui[hostId].smsTouched = true;
  ui[hostId].desired.critical_sms = n;
  const lbl = document.getElementById(`sms-lbl-${hostId}`);
  const rest = document.getElementById(`sms-rest-${hostId}`);
  if (lbl) lbl.textContent = n;
  if (rest && geom) rest.textContent = geom.total - n;
  // Only re-render on release: rebuilding the row mid-drag would destroy the slider.
  if (live) refresh(hostId);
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

// Graphics is a host-level state, not staged config: stopping gdm takes effect immediately and
// frees the measurement GPU. Turning it off also drops the viewers (nothing to present to).
function toggleGraphics(hostId) {
  const h = last[hostId] || {}, u = ui[hostId];
  const enable = h.graphics_enabled === false;  // currently off -> turn back on
  if (!enable) { u.desired.cam = false; u.desired.depth = false; }
  fetch("/control", {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify({host_id: hostId, action: "graphics", enabled: enable}),
  }).catch(() => {});
  // 20 s: the probe runs every 5 s and stopping/starting gdm is not instant, so give confirmation
  // room. If it never arrives the switch reverts on its own rather than lying about host state.
  gfxPending[hostId] = {want: enable, until: Date.now() + 20000};
  if (last[hostId]) last[hostId].graphics_enabled = enable;  // optimistic; poller confirms
  refresh(hostId);
}

// A toggle flips the desired bit instantly. Depth map implies AI Workload; turning AI Workload
// off also drops Depth map (depth comes from the AI branch). If the pipeline is already running,
// apply live via a restart; if it's offline, just stage the choice until the user hits Start.
// A toggle flips the desired bit ONLY — it never restarts the pipeline (uniform whether the
// pipeline is running or not). The change is applied later via Start/Restart. Depth map implies
// AI Workload; turning AI Workload off also drops Depth map (depth comes from the AI branch).
function toggle(hostId, which) {
  const d = ui[hostId].desired;
  // No "load" case: the AI workload is chosen from the model dropdown, where "off" is one of
  // the options. See setAiModel.
  if (which === "cam")      { d.cam = !d.cam; }
  if (which === "depth")    { d.depth = !d.depth; if (d.depth) d.load = true; }
  if (which === "rtos")     { d.rtos = !d.rtos; }
  if (which === "pin")      { d.pin = !d.pin; }
  if (which === "greenctx") { d.greenctx = !d.greenctx; }
  // "igpu" is a disabled placeholder — not toggleable yet.
  if (which === "distributed") { d.distributed = !d.distributed; }
  if (which === "mps")         { d.mps = !d.mps; }
  refresh(hostId);
}

// Apply the desired config: Start when offline, Restart when running. Sets applied = desired so
// the config is no longer "dirty". load/cam/depth + the determinism knobs (K1+K2, Green Context)
// are all sent; "Distributed Apps" (V2) is the only control not wired yet.
function apply(hostId) {
  const u = ui[hostId], h = last[hostId] || {};
  const running = ["live", "starting", "restarting"].includes(displayStatus(hostId, h));
  u.pendingStop = false;
  u.pendingStart = true; u.pendingIsRestart = running;
  u.pendingSince = Date.now(); u.runIdAtClick = h.run_id ?? null;
  u.applied = { ...u.desired };
  ctl(hostId, running ? "restart" : "start", u.desired);
  refresh(hostId);
}

function stop(hostId) {
  const u = ui[hostId];
  u.pendingStart = false;
  u.pendingStop = true; u.stopSince = Date.now();
  ctl(hostId, "stop", u.desired);
  refresh(hostId);
}

function ctl(hostId, action, d) {
  // Determinism knobs: the merged "Real-Time CPU" button is K1+K2; Green Context is K3. Sent as
  // a comma list the aggregator forwards to run_app as KNOBS -> --knobs. `distributed` selects the
  // critical_path_distributed two-process build instead of critical_path (aggregator -> DISTRIBUTED).
  const ks = [];
  if (d.rtos) ks.push("k1");      // RT scheduling policy
  if (d.pin) ks.push("k2");       // dedicated worker threads + core affinity
  if (d.greenctx) ks.push("k3");  // green-context SM partition
  fetch("/control", {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify({host_id: hostId, action, load: !!d.load,
                          show_camera: !!d.cam, show_depth: !!d.depth,
                          knobs: ks.join(","), distributed: !!d.distributed, mps: !!d.mps,
                          kernel: d.kernel || "roi", bodies: d.bodies || 65536,
                          critical_sms: d.critical_sms,
                          ai_size: d.ai_size || 714,
                          ai_model: d.ai_model || "DA3-BASE",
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
                          sim_chunk: d.sim_chunk,
                          video_format: d.video_format, video_width: d.video_width,
                          video_height: d.video_height, video_fps: d.video_fps}),
  }).catch(() => {});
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
