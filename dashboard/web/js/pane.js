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
function setActive(hostId) {
  activeHost = hostId;
  for (const id in panes) panes[id].el.classList.toggle("active", +id === hostId);
  for (const id in tabs) tabs[id].classList.toggle("active", +id === hostId);
  const h = last[hostId];
  if (h) renderMeasureTabs(hostId, measureAvailability(h));
  // The charts/hists were last sized/drawn while hidden (0-width); re-fit at real size.
  fitPane(hostId);
}

let _resizeTimer = null;
window.addEventListener("resize", () => {
  clearTimeout(_resizeTimer);
  _resizeTimer = setTimeout(() => { if (activeHost !== null) fitPane(activeHost); }, 120);
});

function drawHist(canvas, vals, p99, color) {
  color = color || "#58a6ff";
  const ctx = canvas.getContext("2d");
  const W = canvas.width = canvas.clientWidth, H = canvas.height = canvas.clientHeight;
  ctx.clearRect(0, 0, W, H);
  if (!vals.length) return;
  const lo = Math.min(...vals), hi = Math.max(...vals);
  const BINS = 40, span = (hi - lo) || 1;
  const bins = new Array(BINS).fill(0);
  for (const v of vals) bins[Math.min(BINS - 1, Math.floor((v - lo) / span * BINS))]++;
  const bmax = Math.max(...bins);
  const bw = W / BINS;
  ctx.fillStyle = color;
  for (let i = 0; i < BINS; i++) {
    const h = (bins[i] / bmax) * (H - 24);
    ctx.fillRect(i * bw + 1, H - 16 - h, bw - 1.5, h);
  }
  // p99 marker
  const px = (p99 - lo) / span * W;
  ctx.strokeStyle = "#f778ba"; ctx.lineWidth = 1.5;
  ctx.beginPath(); ctx.moveTo(px, 0); ctx.lineTo(px, H - 16); ctx.stroke();
  ctx.fillStyle = "#8b949e"; ctx.font = "10px sans-serif";
  ctx.fillText(lo.toFixed(2), 2, H - 4);
  ctx.fillText(hi.toFixed(2) + " ms", W - 56, H - 4);
  ctx.fillStyle = "#f778ba"; ctx.fillText("p99", Math.min(W - 24, px + 3), 12);
}

// Anything registered and not yet run, on any device. The dot exists because the whole point of
// a queue is that you fill it on one page and go back to watching another -- and an experiment
// you forgot to press Run on looks identical to one that has not finished.
//
// A RUNNING queue does not count as pending: it is already doing what you asked, and a flashing
// reminder for something in progress is noise.
function updatePendingDot(hosts) {
  // "Registered and not running" is a fact about the LAB, not about one device. A run spans every
  // device's queue but only the machine currently being measured carries `run` in its snapshot, so
  // asking each host in isolation would light the dot for the two that are merely waiting their
  // turn -- the dot would flash hardest exactly while the driver is working.
  const active = Object.values(hosts).some(h => h.bench && h.bench.run && h.bench.run.active);
  // NOT YET MEASURED, not merely registered. A point stays in the queue after it runs -- that is
  // how you re-run it -- so "the queue is non-empty" flashed forever on a bench whose whole matrix
  // had already been measured. A dot that is always on is a dot nobody reads.
  const pending = !active && Object.values(hosts).some(h => {
    const b = h.bench;
    if (!b || !b.queue) return false;
    return b.queue.some(e => {
      const done = (b.results || []).filter(r => r.experiment_id === e.id).length;
      return done < (e.repeats || 1);
    });
  });
  const dot = document.getElementById("pending-dot");
  if (dot && dot.hidden === pending) dot.hidden = !pending;
}

function readinessView(profile) {
  const readiness = (profile && profile.readiness) || {};
  const status = readiness.status || (profile && profile.setup_complete ? "legacy_ready" : "needs_setup");
  if (status === "ready") {
    const source = readiness.selected_source;
    const validation = (((readiness.source_evidence || {})[source] || {}).validation || {});
    if ((source === "hsb" || source === "v4l2") && validation.status === "ready") {
      const sourceLabel = source === "hsb" ? "HSB" : "V4L2";
      const caveat = source === "hsb"
        ? "HSB source timestamp → memory remains experimental; Sensor Readout and allowed host metrics keep their per-row qualification."
        : "V4L2 has no source-side timestamp; source-to-memory and Sensor Readout remain unavailable.";
      return {operational: true, label: `ready · ${sourceLabel} exercised`, cls: "okpill",
              detail: `Synthetic load smoke and the ${sourceLabel} 2-topology, 3×2000 physical baseline passed. ${caveat}`};
    }
    return {operational: true, label: "operationally ready", cls: "okpill",
            detail: "Setup evidence is complete; benchmark rows and metrics are qualified separately."};
  }
  if (status === "experimental") {
    return {operational: true, label: "experimental", cls: "warnpill",
            detail: "Operational, but some setup evidence is incomplete; benchmark qualification remains per result and metric."};
  }
  if (status === "legacy_ready") {
    return {operational: true, label: "legacy ready", cls: "warnpill",
            detail: "Operational evidence predates component readiness; re-run onboarding before release."};
  }
  if (status === "failed") {
    return {operational: false, label: "setup failed", cls: "warnpill",
            detail: readiness.error || "Onboarding failed; inspect its readiness report."};
  }
  if (status === "in_progress") {
    return {operational: false, label: "setting up", cls: "warnpill",
            detail: "Onboarding is in progress; component state updates as each postcondition passes."};
  }
  return {operational: false, label: "needs setup", cls: "warnpill",
          detail: "Run the repository onboarding skill or `python -m labctl onboard`."};
}

// The Home page. Deliberately the landing page, because the first time anyone opens this there
// is nothing to chart — and a blank Hosts page with no tabs answers none of the questions a new
// user actually has, which are "is anything registered?" and "what do I do next?".
//
// It states the count first because that is the single fact that decides everything else: zero
// means go to Settings, some-but-unprovisioned means go and run the agents, all-ready means go
// and measure.
function renderHome(hosts) {
  const ids = Object.keys(hosts).map(Number).sort((a, b) => a - b);
  const profs = ids.map(id => (hosts[id].profile) || {});
  const readiness = profs.map(readinessView);
  const ready = readiness.filter(item => item.operational).length;
  const pending = profs.length - ready;
  const el = document.getElementById("home-body");

  const key = `${ids.join(",")}|${ready}|${pending}|${profs.map((p, i) =>
    `${p.name}:${readiness[i].label}`).join(",")}`;
  if (el.dataset.key === key) return;   // static content; repaint only when the lab changes
  el.dataset.key = key;

  const list = ids.length
    ? `<table class="homelist"><tbody>` + ids.map((id, i) => {
        const p = profs[i];
        const state = readiness[i];
        // The name from THIS snapshot, not hostName() -- that reads `last`, which on the first
        // paint has not been filled in yet, so every row read "host 1", "host 2"...
        return `<tr><td><b>${esc(p.name || `host ${id}`)}</b></td>` +
          `<td class="qmeta">${esc(p.device_family || "—")}</td>` +
          `<td class="qmeta">${esc(p.address || p.alias || "")}</td>` +
          `<td><span class="${state.cls}" title="${esc(state.detail || "")}">` +
          `${esc(state.label)}</span></td></tr>`;
      }).join("") + `</tbody></table>`
    : "";

  // What to do next depends only on the counts, so there is exactly one instruction on screen
  // rather than a menu of everything the lab can do.
  let next;
  if (!ids.length) {
    next = `<h3>No devices registered yet</h3>
      <p>Add the machine you want to measure: <b>⚙ Settings</b> (top right) →
         <b>Add New Host Device</b>. You will need its IP address, and passwordless SSH to it
         from this laptop.</p>
      <p class="qmeta">Pick its device family if you know it, or choose <b>Other</b> and the
         dashboard will ask the machine what it is.</p>`;
  } else if (pending) {
    next = `<h3>${pending} device${pending > 1 ? "s need" : " needs"} setup</h3>
      <p>Use the repository onboarding agent workflow shown below. Device controls stay disabled
         until both synthetic topology smoke tests produce effective manifests.</p>`;
  } else {
    next = `<h3>All ${ready} device${ready > 1 ? "s are" : " is"} set up</h3>
      <p>Go to <b>Hosts</b> to configure a run and press Start, or <b>Experiments</b> to queue
         A/B comparisons and let the driver work through them.</p>`;
  }

  /*
   * SET UP A NEW HOST DEVICE — always on the page, not only while something is pending.
   *
   * It used to be one branch of the "what next" card, so it vanished the moment every registered
   * machine was ready. That is exactly backwards: a lab where everything works is the state you
   * are in when you go to ADD the next machine, and at that moment the instructions for doing so
   * had disappeared. Adding a device is a standing action, not a phase of onboarding.
   *
   * The count still changes the wording -- with something pending it says which -- but the card
   * and its example prompt are there either way.
   */
  const setupCard =
    `<div class="homecard"><h3>Set Up New Host Device</h3>` +
    // Only the pending count earns a line of its own. The all-ready case used to add a sentence
    // restating where the Add button is, which is one nav item away and visible from here.
    (pending
      ? `<p><b>${pending} device${pending > 1 ? "s are" : " is"} registered but not yet built.</b>
           Run the agents below against ${pending > 1 ? "each of them" : "it"}.</p>`
      : ``) +
    `<p>Use AI agents — skills are provided.<br>
       <span class="promptline">Example prompt:
         <code class="prompt">Set up Determinism Lab for my IGX Thor T7000 device at &lt;IP address&gt;</code></span>
       For more agent prompt examples, refer to README.md.</p></div>`;

  // No count line above the table: it said "4 devices · 3 ready · 1 needs setup" directly above a
  // table with four rows and a ready/needs-setup pill on each. And no "what this measures"
  // explainer -- that is the README's job, and this page is read every day by people who already
  // know.
  // The setup card comes last on a working lab (you are here to measure, not to onboard) but
  // FIRST when there is nothing registered at all -- then it is the only thing to do.
  el.innerHTML = ids.length
    ? `<div class="homecard"><h3>All Host Devices</h3>${list}</div>
       <div class="homecard">${next}</div>
       ${setupCard}`
    : `<div class="homecard">${next}</div>${setupCard}`;
}

function setHostBenchmarkLock(hostId, active) {
  const notice = document.getElementById(`benchlock-${hostId}`);
  const work = document.getElementById(`hostwork-${hostId}`);
  if (notice) notice.hidden = !active;
  if (!work) return;
  work.classList.toggle("benchmark-locked", active);
  work.inert = active;
  work.setAttribute("aria-disabled", active ? "true" : "false");
}

function render(msg) {
  const benchmarkActive = Object.values(msg.hosts).some(
    h => h && h.bench && h.bench.run && h.bench.run.active);
  runtimeDrawerBenchmarkLock(benchmarkActive);
  renderHome(msg.hosts);
  renderExperiments(msg.hosts);
  updatePendingDot(msg.hosts);
  for (const [hid, h] of Object.entries(msg.hosts)) {
    const hostId = +hid;
    if (!panes[hostId]) { mkPane(hostId); mkTab(hostId); }
    if (activeHost === null) setActive(hostId);
    const p = panes[hostId];
    // Keep showing what the user asked for until the probe confirms it (or we time out and let
    // the truth back in, so a failed gdm stop/start is not hidden forever).
    last[hostId] = h;
    const paused = document.getElementById(`monitorpaused-${hostId}`);
    if (paused) paused.hidden = h.monitoring_pause_reason !== "benchmark";
    // Refresh the tab label now that the profile is in hand. Cheap, and it is also how a rename
    // from Settings shows up -- the next payload carries the new name and the tab follows.
    const tn = document.getElementById(`tab-name-${hostId}`);
    if (tn && tn.textContent !== hostName(hostId)) tn.textContent = hostName(hostId);
    if (!ui[hostId]) {
      const prof = profileOf(hostId) || {};
      // first sight: seed the desired config from whatever's actually running. `desired` is what
      // the buttons show (sticky); `applied` is what the running pipeline was last (re)started
      // with. Buttons never restart on click — they only mutate `desired`; the Start/Restart
      // button is what actually applies `desired`. dirty = desired != applied (see isDirty).
      const seed = {
        load: h.knobs.includes("load"), cam: !!h.show_camera, depth: !!h.show_depth,
        application_id: h.application_id ||
          ((applicationForTopology(!!h.distributed) || DEFAULT_APPLICATION || {}).id || ""),
        distributed: !!h.distributed,     // compatibility field derived from application_id below
        mps: !!h.mps,                     // CUDA MPS (host daemon; restart-gated)
        graphical_desktop: true,          // staged per run; terminal paths always restore ON
        rtos: h.knobs.includes("k1"),     // K1: SCHED_FIFO / RT scheduling policy
        pin: h.knobs.includes("k2"),      // K2: dedicated worker threads + core affinity
        greenctx: h.knobs.includes("k3"), // K3: CUDA green-context SM partition
        scheduling: cloneConfig(((h.effective_config || {}).scheduling_effective) ||
          ((h.effective_config || {}).scheduling) ||
          defaultScheduling(h.knobs.includes("k1"), h.knobs.includes("k2"))),
        ai_size: h.ai_input_size || 714,  // AI input resolution = antagonist intensity dial
        ai_model: h.ai_model || DEFAULT_AI_MODEL, // catalogued antagonist default
        igpu: false,                      // desktop GPU isolation control (placeholder)
        kernel: h.kernel || "roi",                // critical kernel: off|roi|nbody
        // K3 split. Kernel-dependent, because the measured floor is: see defaultSms.
        critical_sms: defaultSms(hostId, h.kernel || "roi"),
        bodies: h.bodies || 65536,                // nbody dial (work scales as N^2)
        // INGEST SETTINGS. Staged like everything else here, NOT stored in the registry -- a
        // registry value cannot be swept, because there is one per host and registering an
        // experiment captures this staged config rather than the registry. Transport and capture
        // resolution are exactly the things you want two experiments to differ by, so they have
        // to live here. Cabling (bridge address, camera port, /dev/videoN) stays in the registry,
        // where one truth per host is right.
        //
        // Seeded from the profile so a host that has always run one way keeps running that way.
        //
        // `source` is the exception: it IS registry-owned (it says what is physically attached),
        // so it is not staged -- it is mirrored here every tick, purely so `applied` can remember
        // which source the running pipeline was started with. Without that the pane could not
        // tell you that switching HSB -> Simulated needs a restart to take effect.
        //
        // From the PROFILE, not from `h.source`. Those are two different vocabularies and only
        // one of them is the setting: the profile says what this host is configured for
        // (roce | v4l2 | sim), while h.source is what the RUNNING app reports receiving
        // (linux | usb | sim | roce) -- a receiver name, observed from the records. Seeding from
        // the latter would put "usb" in a field whose allowed values are "v4l2", so the launcher
        // would reject it and quietly fall back to the registry, and switching the dropdown would
        // not register as a change until the app had already restarted.
        source: prof.source || "roce",
        // HSB: auto|roce|sockets|coe. Seeded from the REGISTRY like the two below it. It used to
        // be the literal "auto", so a deliberate choice of `sockets` survived exactly as long as
        // the browser tab did and every reload silently went back to auto.
        transport: (prof.hsb_transport || "auto"),
        // `??` not `||`: 0 is the sensor floor and a real choice.
        hsb_digital_gain: ((prof.sensor || {}).digital_gain) ?? 4,
        sim_transport: (prof.sim || {}).transport || "memory",
        sim_width: (prof.sim || {}).width || 1920,
        sim_height: (prof.sim || {}).height || 1080,
        // The browser's size control is geometry, so explicitly clear the CLI-only byte override.
        // Otherwise a saved non-zero sim_bytes silently wins over the staged height at launch.
        sim_bytes: 0,
        sim_fps: (prof.sim || {}).fps || 60,
        // `??`, not `||`: 0 is a REAL value here (send the whole frame in one piece), and an `||`
        // would silently turn that choice back into the 8192 default every time the pane seeded.
        sim_chunk: (prof.sim || {}).chunk ?? 8192,
        video_format: (prof.video || {}).format || "MJPG",
        video_width: (prof.video || {}).width || 1920,
        video_height: (prof.video || {}).height || 1080,
        video_fps: (prof.video || {}).fps || 30,
      };
      const selectedApplication = applicationById(seed.application_id);
      if (selectedApplication) seed.distributed = selectedApplication.topology === "distributed";
      ui[hostId] = {
        desired: cloneConfig(seed), applied: cloneConfig(seed),
        // Which control sections the user has expanded. Kept here (not in the DOM) so it
        // survives the innerHTML rebuild that any config change triggers.
        //
        // OPEN by default. Collapsed made the page tidy and the controls invisible: what you do on
        // a host tab is set a configuration and press Run, and both halves of that configuration
        // started life behind a disclosure triangle -- so the first thing anyone had to learn was
        // that the page had more on it than it appeared to. Someone who wants the charts alone can
        // still collapse them, and that choice sticks for the session.
        sections: {cfg: true, knobs: true},
        pendingStart: false, pendingSince: 0, runIdAtClick: null,
        pendingStop: false, stopSince: 0,
        runFailure: null,
      };
    }

    // The registry owns `source`, so mirror it into `desired` on every tick rather than only at
    // seed time. Changing the dropdown writes the registry and the change arrives in the next
    // payload; picking it up here is what makes it show as a pending change while running.
    // The PROFILE's value, for the reason given at the seed above -- h.source is a receiver name.
    ui[hostId].desired.source = (profileOf(hostId) || {}).source || "roce";

    // tags + controls render from the desired state (see refresh)
    refresh(hostId);
    setHostBenchmarkLock(hostId, benchmarkActive);

    // operator flow diagram reflects the DESIRED config so it previews what Start will run;
    // once live, desired == running so it also mirrors reality. Source/GPU come from server.
    const u = ui[hostId], d = u.desired;
    const observeOnly = isArtifactObserverMode(hostId);
    // The staged ingest settings are in the key because the diagram now PREVIEWS them: changing
    // the source, the transport or the capture resolution has to redraw the front-end boxes
    // immediately, not on the next restart.
    const flowKey = `${d.load}|${d.cam}|${d.depth}|${h.source}|${h.gpu}|${h.camera_mode}`
                  + `|${d.kernel}|${d.bodies}|${d.ai_size}|${d.ai_model}|${d.distributed}`
                  + `|${d.source}|${d.transport}|${d.sim_transport}|${d.sim_width}|${d.sim_height}`
                  + `|${d.video_format}|${d.video_width}|${d.video_height}|${d.video_fps}`
                  + `|${(h.effective_config || {}).result_sync}`;
    if (!observeOnly && p.lastFlowKey !== flowKey) {
      p.lastFlowKey = flowKey;
      drawFlow(hostId, h, d);
    }

    // Every tick, not on the flow key: the drift estimate keeps moving while the diagram does not.
    if (!observeOnly) updateDrift(hostId, h);

    // Measurement rows, one shown at a time via the tab strip. Availability is computed in one
    // place so the tab, the row and the explanation never disagree.
    const avail = measureAvailability(h);
    renderMeasureTabs(hostId, avail);

    const showRow = (key, stats, chart, plot, hist, colour, lock) => {
      const row = p.el.querySelector(`#mrow-${key}-${hostId}`);
      const why = avail[key] || measureEmptyReason(h, key);
      if (why) {
        row.classList.add("no-data");
        document.getElementById(`unavail-${key}-${hostId}`).textContent = why;
      } else {
        row.classList.remove("no-data");
        fillRow(hostId, key, stats, chart, plot, hist, colour, lock);
      }
    };

    for (const metric of MEASURES) {
      const stats = h[`stats_${metric.field}`] ||
        (metric.metricId === "critical_compute" ? h.stats : {}) || {};
      showRow(metric.key, stats, h[`chart_${metric.field}`] || [], p.plots[metric.key],
              p.hists[metric.key], metric.color, metric.lockScale && lockY);
    }
  }
}

// stat cells shared by both rows (values are milliseconds).
function statCells(s) {
  const absoluteJitter = s.abs_jitter ??
    (s.max != null && s.min != null ? s.max - s.min : null);
  const cells = [
    ["p50", "P50", s.p50, "ms"], ["p99", "P99", s.p99, "ms"],
    ["mean", "MEAN", s.mean, "ms"], ["std", "STD", s.std, "ms"],
    ["max", "MAX ⟨run⟩", s.max, "ms"],
    ["jitter", "ABS jitter", absoluteJitter, "ms"], ["n", "SAMPLES", s.n, ""],
  ];
  return cells.map(([cls, name, v, unit]) =>
    `<div class="stat ${cls}"><div class="v">${esc(v ?? "–")}</div>` +
    `<div class="k">${name}${unit ? ` <span class="unit">${unit}</span>` : ""}</div></div>`).join("");
}

function fillRow(hostId, key, s, chart, plot, hist, color, lockScale) {
  document.getElementById(`stats-${key}-${hostId}`).innerHTML = statCells(s);
  const xs = chart.map((_, i) => i);
  plot.setData([xs, chart]);
  if (lockScale) plot.setScale("y", {min: 0, max: 15});  // ms, shared scale for comparison
  drawHist(hist, chart, s.p99 || 0, color);
}

function fnode(x, y, w, h, cls, label, sub) {
  const dim = cls === "n-load-off";
  return `<rect class="node ${cls}" x="${x}" y="${y}" width="${w}" height="${h}" rx="7"/>` +
    `<text class="label${dim ? " load-off-txt" : ""}" x="${x + w / 2}" y="${y + (sub ? 19 : 25)}" text-anchor="middle">${esc(label)}</text>` +
    (sub ? `<text class="sub${dim ? " load-off-txt" : ""}" x="${x + w / 2}" y="${y + 32}" text-anchor="middle">${esc(sub)}</text>` : "");
}

function drawFlow(hostId, h, u) {
  const loadOn = u.load;
  const camOn = u.cam;
  const depthOn = u.depth;
  const lc = loadOn ? "n-load-on" : "n-load-off";
  const le = loadOn ? "edge-load-on" : "edge-load-off";
  const camCls = camOn ? "n-cam-on" : "n-load-off";
  const depthCls = depthOn ? "n-depth-on" : "n-load-off";  // grey when the depth view is off
  const src = (h.source || "?").toUpperCase();
  const gpu = (h.gpu || "?").toUpperCase();
  const CAM_MODE = {0: "IMX274 · 4K@60fps", 1: "IMX274 · 1080p@60fps", 2: "IMX274 · 4K@60fps"};
  const cam = CAM_MODE[h.camera_mode] || "IMX274 · 4K@60fps";
  // The three leading nodes differ by source: HSB (IMX274->receiver->CSI/Bayer) vs USB webcam
  // (C615->V4L2 capture->FormatConverter). The critical + AI tail is identical either way.
  //
  // WHICH FRONT-END comes from the CONFIGURED source, not from `h.source`.
  //
  // Those are two different facts and only one of them exists when you need it: `h.source` is the
  // receiver the RUNNING app reports (usb | linux | coe | roce | sim), so on an offline host it is
  // stale or absent, and switching the Source dropdown left the diagram drawing the old front-end
  // until something was actually launched. The configured source (roce | v4l2 | sim) is known
  // immediately, which is what lets this diagram do its job -- previewing what Run will start.
  const cfgSrc = (u.source || "").toLowerCase();
  const isUsb = cfgSrc ? cfgSrc === "v4l2" : (h.source || "").toLowerCase() === "usb";
  const isSim = cfgSrc ? cfgSrc === "sim" : (h.source || "").toLowerCase() === "sim";
  // The synthetic front-end has no camera node to draw, so the first box names what it IS: a
  // generator, with the payload it produces. Drawing a camera there would be the one label on this
  // page that is not true of the machine in front of you.
  //
  // STAGED geometry, not the saved profile's: this previews the next Run, and those differ exactly
  // when someone has just changed the resolution and not pressed Run yet -- which is the moment
  // the preview is worth having.
  const simW = u.sim_width || ((h.profile && h.profile.sim) || {}).width;
  const simH = u.sim_height || ((h.profile && h.profile.sim) || {}).height;
  const simMb = (simW && simH) ? (simW * simH * 4 / 1048576).toFixed(1) + " MB" : "";
  // The webcam's mode is staged too, and MJPG vs YUYV is a 30-vs-5 fps difference on the C615 --
  // the kind of thing that belongs on a diagram people screenshot.
  const usbMode = `${u.video_format || "MJPG"} · ${u.video_width || 1920}×${u.video_height || 1080}`
                + `@${u.video_fps || 30}`;
  const camLabel = isSim ? ["Frame Generator", `${simW || "?"}×${simH || "?"} · ${simMb}`]
                 : isUsb ? ["USB Webcam", usbMode]
                 :         ["HSB Camera", cam];
  // Name the front-end the app REPORTS, not an assumed one. This was a two-way usb/HSB split that
  // labelled every HSB host "ROCE receiver", which is false on the Mini: it has no RDMA NIC and
  // takes the same HSB stream through LinuxReceiverOp over UDP sockets.
  const srcKey = (h.source || "").toLowerCase();
  const SRC_LABEL = {
    usb:   {rx: "V4L2 capture",   how: "USB"},
    linux: {rx: "Linux receiver", how: "UDP sockets"},
    coe:   {rx: "CoE receiver",   how: "CoE"},
    roce:  {rx: "RoCE receiver",  how: "RoCE"},
  };
  // The synthetic path's receiver box names the TRANSPORT under test, because that is the whole
  // reason the source exists as more than a stand-in -- "memory" and "udp" are different
  // measurements on the same machine and the graph has to say which one you are looking at.
  const sl = isSim
    ? {rx: "Sim receiver", how: SIM_HOW[u.sim_transport] || u.sim_transport || "memory"}
    : isUsb
    ? SRC_LABEL.usb
    // HSB: the RUNNING receiver when there is one, because `auto` resolves on the device and only
    // the app can say which way it went. Offline, the staged transport is the best available
    // answer -- and `auto` is shown as "auto" rather than guessed at, since guessing here is the
    // exact mistake that once labelled every HSB host "RoCE receiver" including the Mini, which
    // has no RDMA NIC and takes the same stream over UDP sockets.
    : (SRC_LABEL[srcKey]
       || {rx: (u.transport && u.transport !== "auto" ? u.transport.toUpperCase() : "HSB")
                 + " receiver",
           how: u.transport === "auto" || !u.transport ? "auto" : u.transport});
  const rxLabel = [sl.rx, sl.how + " → " + gpu];
  const prepLabel = (isUsb || isSim) ? ["Frame Prep", "RGBA complete"]
                                     : ["Frame Prep", "unpack + demosaic"];
  const aiSize = u.ai_size || 714;
  // Name the model actually selected. This said "V3 BASE" unconditionally, which was wrong the
  // moment the antagonist became switchable -- and the graph is the thing people screenshot.
  const aiModelLabel = ((u.ai_model || DEFAULT_AI_MODEL).replace("DA3-", "V3 ")) +
    " · dynamic TRT";
  const preLabel = ["Resize + convert", `→ ${aiSize}² fp32`];
  const camEdge = camOn ? "edge-cam-on" : "edge-load-off";
  const depthEdge = depthOn ? "edge-depth-on" : le;
  // The critical node reflects the selected critical kernel (and its dial, for N-body).
  const kernelNode = u.kernel === "nbody" ? ["N-Body", `${fmtK(u.bodies)} bodies`]
                   : u.kernel === "off"   ? ["(no compute)", "pipeline only"]
                   :                        ["ROI reduce", "128² mean"];
  const dist = !!u.distributed;
  const svg = `<svg viewBox="0 0 940 ${loadOn ? 212 : 168}" preserveAspectRatio="xMidYMid meet">
    <defs><marker id="arrow" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6"
      orient="auto"><path d="M0,0 L10,5 L0,10 z" fill="context-stroke"/></marker></defs>
    <text class="band" x="8" y="57" fill="#d29922">source to memory</text>
    <text class="band" x="288" y="57" fill="#3fb950">Frame Prep</text>
    <!-- Start the band label at the critical-workload node, not at Frame Prep.  Keeping both at
         x=288 made Critical Path look translated one box to the left of N-Body/ROI. -->
    <text class="band" x="436" y="12" fill="#58a6ff">Critical Path</text>
    <text class="band" x="712" y="12" fill="${camOn ? "#39c5cf" : "#6e7681"}">camera view${camOn ? "" : " (off)"}</text>
    <text class="band" x="436" y="104" fill="${loadOn ? "#f85149" : "#6e7681"}">AI Path${loadOn ? "" : " (off)"}</text>
    <text class="band" x="746" y="104" fill="${depthOn ? "#a371f7" : "#6e7681"}">depth view${depthOn ? "" : " (off)"}</text>
    ${dist ? `
    <!-- STEPPED, not a rectangle. Process 1 straddles two rows: the sensor row (y=66..108,
         x<=386) and the critical-compute row (y=19..61, x>=436). No rectangle holds both without
         hitting something -- deep enough for the sensor row (y=114) and it clips the AI nodes that
         start at y=111; shallow enough to clear them (y=84) and it slices through the sensor
         boxes, which is what it used to do. So it steps: deep on the left where nothing sits
         below, shallow on the right where the AI branch passes underneath on its way out.
         The right leg stops at y=70, not y=86, to clear the camera-viz edge running along y=87 --
         at 86 the dashed line and that solid edge would be 1px apart and read as one doubled line.
         The step is at x=410 rather than 386 so the prep->kernel curve, which bulges to y~80
         around x=400, stays inside instead of briefly popping out and back in.
         Corners are r=9 to match the rx=9 on the other three envelopes; the one at (410,70) is
         concave, hence sweep=0 there and sweep=1 everywhere else. -->
    <path class="proc proc-crit" d="M11,4 H693 A9,9 0 0 1 702,13 V61 A9,9 0 0 1 693,70
      H419 A9,9 0 0 0 410,79 V105 A9,9 0 0 1 401,114 H11 A9,9 0 0 1 2,105 V13 A9,9 0 0 1 11,4 Z"/>
    <text class="proclabel proc-crit" x="10" y="17" fill="var(--crit)" stroke="none">process 1</text>
    <rect class="proc proc-ai" x="424" y="92" width="310" height="${loadOn ? 120 : 66}" rx="9"/>
    <text class="proclabel proc-ai" x="432" y="${loadOn ? 205 : 151}" fill="var(--load)"
      stroke="none">process 2</text>
    ${camOn ? `
    <rect class="proc proc-cam" x="706" y="10" width="160" height="68" rx="9"/>
    <!-- The envelope is 8px taller than the node it wraps so the label has somewhere to live.
         The viewer node fills y=19..61; at 8px the glyphs sit ~6px above the baseline, so a
         baseline of 66 still clipped it. 74 clears the node and stays inside the box (10..78). -->
    <text class="proclabel proc-cam" x="714" y="74" fill="#39c5cf" stroke="none">process 3</text>` : ""}
    ${depthOn ? `
    <rect class="proc proc-depth" x="740" y="102" width="152" height="68" rx="9"/>
    <!-- Same treatment: the depth viewer fills y=111..153, so the baseline goes to 166 inside a
         box extended to 102..170. -->
    <text class="proclabel proc-depth" x="748" y="166" fill="#a371f7" stroke="none">process 4</text>` : ""}
` : ""}
    <path class="edge" d="M136,87 L152,87"/>
    <!-- t1 is at the receiver; row evidence decides whether the complete t1->t2 span qualifies. -->
    <path class="edge edge-prep" d="M272,87 L282,87"/>
    <path class="edge edge-crit" d="M386,87 C408,87 414,40 436,40"/>
    <path class="edge ${le}${dist ? " ucxx-edge" : ""}" d="M386,87 C408,87 414,132 436,132"/>
    <path class="edge ${camEdge}${dist ? " ucxx-edge" : ""}" d="M386,87 L786,87 L786,61"/>
    <path class="edge edge-crit" d="M532,40 L560,40"/>
    <path class="edge ${le}" d="M556,132 L584,132"/>
    <path class="edge ${depthEdge}${dist ? " ucxx-edge" : ""}" d="M722,132 L746,132"/>
    ${fnode(8, 66, 128, 42, "n-shared", camLabel[0], camLabel[1])}
    ${fnode(152, 66, 120, 42, "n-shared", rxLabel[0], rxLabel[1])}
    ${fnode(282, 66, 104, 42, "n-prep", prepLabel[0], prepLabel[1])}
    ${fnode(436, 19, 96, 42, u.kernel === "off" ? "n-load-off" : "n-critical",
            kernelNode[0], kernelNode[1])}
    ${fnode(560, 19, 132, 42, "n-critical", "Benchmark", "record latency")}
    ${fnode(712, 19, 148, 42, camCls, "Holoviz", "camera feed")}
    ${fnode(436, 111, 120, 42, lc, preLabel[0], preLabel[1])}
    ${fnode(584, 111, 138, 42, lc, "Depth Anything", aiModelLabel)}
    ${fnode(746, 111, 138, 42, depthCls, "Holoviz", "depth map")}
    ${loadOn ? `
    <path class="edge ${le}" d="M653,153 L653,166"/>
    ${fnode(584, 166, 138, 38, lc, "AI Benchmark", "record AI latency")}` : ""}
  </svg>`;
  document.getElementById(`flow-${hostId}`).innerHTML = svg;

  // The host path covers the complete same-clock receiver-to-result interval. Its row-level
  // qualification still depends on synchronization, transport semantics, provenance, and setup.
  const kname = u.kernel === "nbody" ? `N-Body (${fmtK(u.bodies)})`
              : u.kernel === "off"   ? "no compute"
              :                        "ROI reduce";
  const effective = h.effective_config || {};
  const resultSync = effective.result_sync === true;
  const resultEndpoint = resultSync ? "synchronized critical-path result"
    : (effective.result_sync === false ? "unsynchronized critical-path endpoint"
                                      : "unverified critical-path endpoint");
  const effectiveTransport = String(effective.transport || h.source ||
    (cfgSrc === "roce" ? u.transport : "")).toLowerCase();
  const coeBoundary = effectiveTransport === "coe";
  const pipe = `${kname} → ${resultEndpoint}`;
  const hostQualification = !resultSync
    ? `INVALID FOR COMPARISON: result_sync must be explicitly true; false or missing evidence ` +
      `does not establish the synchronized endpoint and invalidates the entire row.`
    : coeBoundary
    ? `EXPERIMENTAL FOR CoE: its t1 boundary follows fused conversion, unlike the other ` +
      `transports. Do not compare it across transports.`
    : `COMPARISON CANDIDATE only when the captured row passes provenance, clock, source, and ` +
      `sample-quality gates.`;
  const titleH = document.getElementById(`rowtitle-h-${hostId}`);
  if (titleH) {
    titleH.dataset.tip =
      `What's measured: t2 − t1, from the post-receiver host observation through preparation, ` +
      `${pipe}.\n` +
      `Both endpoints use the paired host monotonic clock. ${hostQualification}\n` +
      `When qualified, use this whole path for device and knob comparisons. The two tf hand-off components ` +
      `below are useful diagnostics, but their asynchronous boundary does not split GPU work.`;
  }

  // tf->t2 is an asynchronous hand-off diagnostic, not kernel-only execution time.
  const titleC = document.getElementById(`rowtitle-c-${hostId}`);
  if (titleC) {
    titleC.dataset.tip =
      `What's observed: t2 − tf, from the asynchronous preparation enqueue stamp to the ` +
      `${resultEndpoint}.\n` +
      `${pipe}.\n` +
      `Preparation is asynchronous, so pending unpack/demosaic or format-conversion work can ` +
      `finish inside this interval. It is therefore NOT kernel-only time.\n` +
      `EXPERIMENTAL DIAGNOSTIC: use Critical Path only when its row is qualified.`;
  }

  // t1->tf ends at asynchronous enqueue and does not prove that preparation completed.
  const titleP = document.getElementById(`rowtitle-p-${hostId}`);
  if (titleP) {
    titleP.dataset.tip =
      `What's observed: tf − t1, from the post-receiver host stamp until preparation has been ` +
      `enqueued for downstream use.\n` +
      (isUsb ? `Format conversion is queued for RGBA.\n`
             : `CSI/Bayer unpack, optical-black correction and demosaic are queued.\n`) +
      `tf is a hand-off stamp, not a CUDA completion event, so this does NOT mean the frame is ` +
      `ready on the GPU. Pending work can appear in Prep Enqueue → Result.\n` +
      `EXPERIMENTAL DIAGNOSTIC: use Critical Path only when its row is qualified.`;
  }

  // AI timing covers accepted work inside the local role; the distributed entry point differs.
  const titleA = document.getElementById(`rowtitle-a-${hostId}`);
  if (titleA) {
    titleA.dataset.tip =
      `What's measured: topology-local accepted AI work to the synchronized Depth Anything ` +
      `result; admission drops are counted separately.\n` +
      (dist
        ? `DISTRIBUTED IS EXPERIMENTAL: timing begins after UCXX receive and cannot observe ` +
          `upstream sender or in-flight network drops. Do not compare it with the single-process ` +
          `pre-workload boundary as end-to-end branch latency.\n`
        : `In single-process mode the entry boundary is before the local AI workload.\n`) +
      `Deliberately SOFT real-time: it is frame-paced at 60 fps, so it should keep up, but a ` +
      `miss degrades only its own output. Critical Path is the HARD real-time metric.\n` +
      `The 16.7 ms line is one frame period. Raise the input resolution until this row crosses ` +
      `it while Critical Path holds — that contrast is the demo.`;
  }

  // Source timestamp -> post-receiver observation. Qualification depends on the source contract.
  const titleT = document.getElementById(`rowtitle-t-${hostId}`);
  if (titleT) {
    titleT.dataset.tip = isUsb
      ? `What's measured: source timestamp to memory — NOT available on the USB path.\n` +
        `The webcam provides no source-side timestamp, so there is no t0 observation to compare ` +
        `with the post-receiver host stamp.\n` +
        `USB webcam → V4L2 capture.`
      : isSim
      ? `What's measured: from the SCHEDULED frame instant to the frame resident in GPU memory, ` +
        `over ${sl.how}.\n` +
        `The generator projects its monotonic schedule onto the same host realtime anchor used by ` +
        `t1, so this is a same-anchor elapsed observation with no cross-clock drift term.\n` +
        `t0 is the instant the frame was DUE, not the moment the generator woke up, so scheduling ` +
        `delay lands in this span rather than disappearing into it.\n` +
        `This is not sensor latency. There is no lens, no exposure and no readout — it is what ` +
        `this machine costs to move ${simMb || "a frame"} into GPU memory over ${sl.how}.`
      : `What's observed: HSB FPGA frame timestamp t0 to host post-receiver observation t1.\n` +
        `HSB camera → ${sl.rx}: this crosses FPGA PTP and host realtime clock domains.\n` +
        `Always EXPERIMENTAL: PTP lock/offset evidence can bound clock alignment, but it does not ` +
        `establish the exact receiver event represented by t1. Do not interpret this absolute ` +
        `value as qualified source-to-memory latency.`;
  }

  const titleR = document.getElementById(`rowtitle-r-${hostId}`);
  if (titleR) {
    titleR.dataset.tip = isUsb
      ? `Sensor Readout is unavailable: V4L2 provides neither FPGA t0 nor tm.`
      : isSim
      ? `Sensor Readout is unavailable: synthetic producer completion is not physical sensor readout.`
      : `What's measured: HSB tm − t0, from FPGA frame timestamp to FPGA payload timestamp.\n` +
        `Both stamps use the same FPGA clock, so this physical Sensor Readout duration does not ` +
        `depend on host PTP offset. An incoherent tm<t0 record invalidates this metric.`;
  }

  // Row subtitles are source-specific too (the USB path has no HSB in it at all, and the HSB
  // hosts do not all use RoCE -- the Mini carries the same stream over UDP sockets).
  // Only the part of the subtitle that depends on the SOURCE is written here — the clock-drift
  // pill and its consequence line are updated every tick by updateDrift(), because ppm moves while
  // the flow diagram does not, and this function only runs when the diagram's key changes.
  const subT = document.getElementById(`rowsub-t-${hostId}`);
  if (subT) {
    subT.textContent = isUsb ? "V4L2 (no source timestamp)"
                     : isSim ? `scheduled source stamp → ${sl.how} (same anchor)`
                             : `HSB timestamp → host post-receiver observation (experimental)`;
  }
}
