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
// The clock-evidence pill, between Source to Memory and its grey subtitle, plus the
// consequence line after that subtitle.
//
// Only this row crosses source/host domains on HSB. Sensor Readout is same-FPGA-clock and the host
// spans are same-host-clock, so cross-clock evidence does not qualify or invalidate those metrics.
//
// The pill carries the number and the full explanation on hover; the consequence line carries what
// it means for THIS row, and only when there is something to say, because a warning that is always
// on screen stops being read. Worth spelling out because drift corrupts the STANDARD DEVIATION as
// well as p50: a linear ramp of amplitude A across the window contributes ~A/sqrt(12) to the std,
// which at 236 ppm over a 33 s window is ~2 ms of pure artefact on top of ~0.1 ms of real jitter.
function updateDrift(hostId, h) {
  const pill = document.getElementById(`driftpill-${hostId}`);
  const note = document.getElementById(`driftnote-${hostId}`);
  if (!pill || !note) return;
  const c = h.clock || {};
  const key = `${h.source}|${h.transport_available}|${c.ready}|${c.ppm}|${c.span_s}` +
              `|${c.ms_per_day}|${c.drift_this_run_ms}`;
  if (pill.dataset.k === key) return;
  pill.dataset.k = key;
  pill.innerHTML = bridgeChip(h);
  const hsb = h.transport_available && !["sim", "usb"].includes((h.source || "").toLowerCase());
  const bad = hsb
              && c.ready && Math.abs(c.ppm) >= 0.05;
  const ramp = bad ? Math.abs(c.ppm) * 33 / 1000 : 0;    // ms across the ~33 s live window
  note.innerHTML = hsb
    ? `<span class="driftbad">  ·  EXPERIMENTAL cross-clock observation; PTP does not establish ` +
      `the t1 receiver event${bad ? ` (≈${ramp.toFixed(1)} ms clock-rate ramp in this window)` : ``}` +
      `</span>`
    : ``;
}

// What status to SHOW. The real pipeline restart lags ~20-40 s; when we've just asked for a
// start/restart we optimistically show "starting up" (flashing) until a NEW run goes live,
// so the click feels instant. Falls back to the server status otherwise (and after a timeout,
// so a start that never comes up doesn't flash forever).
function displayStatus(hostId, h) {
  const u = ui[hostId];
  // Host itself not answering: nothing else we show about it is meaningful.
  if (h.reachable === false) { u.pendingStart = false; u.pendingStop = false; return "unreachable"; }
  if (u.pendingStop) {
    if (h.status === "offline") { u.pendingStop = false; return "offline"; }
    if (Date.now() - u.stopSince > 30000) { u.pendingStop = false; return h.status; }
    return "stopping";
  }
  if (u.pendingStart) {
    const failedAt = Number(h.last_launch_error_at || 0) * 1000;
    if (h.last_launch_error && failedAt >= u.pendingSince) {
      u.pendingStart = false;
      u.runFailure = `${h.last_launch_error} Check Logs for details.`;
      return "failed";
    }
    if (h.status === "live" && h.run_id != null && h.run_id !== u.runIdAtClick) {
      u.pendingStart = false;
      u.runFailure = null;
      return "live";
    }
    if (Date.now() - u.pendingSince > 90000) {
      u.pendingStart = false;
      u.runFailure = "The application did not become live. Check Logs for details.";
      return "failed";
    }
    return u.pendingIsRestart ? "restarting" : "starting";
  }
  // A newly observed live run is stronger evidence than a stale failure remembered from an older
  // attempt (including an application started outside this browser session).
  if (h.status === "live") {
    u.runFailure = null;
    return "live";
  }
  if (u.runFailure) return "failed";
  if (h.status !== "live" && h.last_launch_error) {
    u.runFailure = `${h.last_launch_error} Check Logs for details.`;
    return "failed";
  }
  return h.status;
}

// Render tags + controls from the DESIRED state. Rebuilt only when something changes, so the
// flashing "starting up" tag keeps animating (re-setting innerHTML would restart the CSS anim).
/*
 * SOURCE: what is cabled to this machine, and how it is configured.
 *
 * Lives in Input & Workload before Critical Workload, because it describes the
 * front of the same pipeline the rows below describe. The dropdown comes first and the rest of the
 * line belongs to whichever source is selected -- so adding the synthetic front-end, or USB with
 * detection, is adding an entry and its own tail rather than another row.
 *
 * Unlike the rest of Input & Workload these are NOT staged: `source`, `hsb_ip` and `expander` are
 * cabling, and the launcher and the smoke test read them from the registry rather than from a run.
 * Staging them would leave the registry stale and the smoke test disagreeing with the UI, so they
 * are written the moment they change; the EFFECT still lands on the next start, like everything
 * else here.
 */
// How each synthetic transport is described, in one place: the Source row shows it, the flow
// diagram labels its receiver box with it, and the config panel offers it.
const SIM_HOW = {memory: "device memory", pcie: "pinned host → H2D",
                 udp: "UDP loopback", tcp: "TCP loopback"};

function sourceRow(hostId) {
  const p = profileOf(hostId) || {};
  const h = last[hostId] || {};
  const src = (p.source || "roce");
  // Every host's CURRENT value must be representable, even where the tail is not built yet --
  // otherwise a webcam host's row would read "HSB" and mislabel the machine, which is the exact
  // class of bug the per-run source reporting was introduced to kill.
  const SOURCES = [["roce", "HSB"], ["v4l2", "USB camera"], ["sim", "Simulated"]];
  const sel = `<select class="sel tip" onchange="setSource(${hostId}, this.value)" data-tip="` +
    `What is physically cabled to this machine. Saved immediately -- it is cabling, not a staged ` +
    `setting -- and applied on the next start.&#10;` +
    `Never inferred: a host that quietly measured the wrong front-end would produce numbers that ` +
    `look entirely real.">` +
    SOURCES.map(([v, label]) =>
      `<option value="${v}"${v === src ? " selected" : ""}>${label}</option>`).join("") +
    `</select>`;

  // USB gets the same shape as HSB -- a glyph and a gear -- because it has the same two questions.
  // "Which /dev/videoN" is not answerable by looking (a UVC camera exposes several nodes with the
  // same name and only one captures), and "does this camera do the configured mode" hides a 6x
  // frame-rate cliff: the C615 does 1920x1080 at 30 fps in MJPG and at 5 in YUYV, so getting it
  // wrong makes the webcam the slowest stage in a pipeline that exists to measure the GPU.
  if (src === "v4l2") {
    // The same readout the synthetic row has. A glyph alone says "detection is happy" and nothing
    // about WHAT it settled on -- and the capture mode is the setting that matters most here,
    // because MJPG vs YUYV at 1080p is 30 fps against 5. Staged values, not the saved ones, so
    // this previews what the next Run will use.
    const v = p.video || {};
    const d = (ui[hostId] || {}).desired || {};
    const vf = d.video_format || v.format || "MJPG";
    const vw = d.video_width || v.width, vh = d.video_height || v.height;
    const vfps = d.video_fps || v.fps;
    return `<div class="cfgrow"><span class="rowlabel">Source</span>${sel}` +
      cameraIcon(hostId, h.camera) +
      `<span class="qmeta">${esc(v.device || "/dev/video0")} · ${esc(vf)} · ` +
        `${vw}×${vh} · ${vfps} fps</span>` +
      `<button class="gearbtn tip" onclick="openCamCfg(${hostId})" data-tip="` +
        `Manual override: capture device and mode.&#10;` +
        `Detected automatically — change these only when detection cannot see the camera, or ` +
        `when you want a mode it did not choose.">⚙</button></div>`;
  }
  // Synthetic frames: nothing is plugged in, so there is nothing to detect -- the machine cannot
  // tell you what it is generating. What it gets instead is a readout of what it WILL generate,
  // and a gear for the two dials that decide it: how much data, and what carries it.
  if (src === "sim") {
    const saved = p.sim || {};
    const d = (ui[hostId] || {}).desired || {};
    const sim = {transport: d.sim_transport || saved.transport,
                 width: d.sim_width || saved.width, height: d.sim_height || saved.height,
                 fps: d.sim_fps || saved.fps};
    const bytes = (d.sim_bytes > 0 ? d.sim_bytes : sim.width * sim.height * 4);
    const mb = bytes ? (bytes / (1024 * 1024)).toFixed(1) : "?";
    return `<div class="cfgrow"><span class="rowlabel">Source</span>${sel}` +
      `<span class="srcstate ok tip" data-tip="` +
        `Frames are manufactured on this machine -- no sensor, no camera, no cable.&#10;` +
        `${sim.width}×${sim.height} RGBA (${mb} MB) at ${sim.fps} fps over ${esc(SIM_HOW[sim.transport] || sim.transport || "memory")}.&#10;` +
        `The source schedule and receiver observation share one projected host anchor, so ` +
        `Source to Memory is a same-anchor elapsed observation with no cross-clock drift.&#10;` +
        `NOT sensor latency: there is no lens, no exposure and no readout.">◆</span>` +
      `<span class="qmeta">${sim.width}×${sim.height} · ${mb} MB · ${sim.fps} fps · ` +
        `${esc(SIM_HOW[sim.transport] || sim.transport || "memory")}</span>` +
      `<button class="gearbtn tip" onclick="openSimCfg(${hostId})" data-tip="` +
        `Payload size and transport — the two dials that decide what ingest costs here.">⚙` +
      `</button></div>`;
  }
  if (src !== "roce") {
    return `<div class="cfgrow"><span class="rowlabel">Source</span>${sel}</div>`;
  }

  // Nothing to type and nothing to press. The bridge announces its own address, so the row is a
  // READOUT: a state icon, and a gear for the rare case where detection cannot answer or you know
  // better than it does.
  // A readout too, for the same reason as the other two: the glyph reports detection, not
  // configuration, and "which transport will this actually use" is the question the row is asked.
  //
  // `auto` is printed rather than hidden, and printed as "auto" rather than resolved: it resolves
  // ON THE DEVICE at startup, to roce or sockets depending on whether an RDMA device is present,
  // so any value shown here would be a guess. When the app is running, h.source names the receiver
  // that actually won -- so the row can say `auto -> RoCE` and be telling the truth about both.
  const b = h.bridge || {};
  const d = (ui[hostId] || {}).desired || {};
  const want = d.transport || p.hsb_transport || "auto";
  const RX = {roce: "RoCE", linux: "UDP sockets", coe: "CoE"};
  const actual = RX[(h.source || "").toLowerCase()];
  const tport = (want === "auto" && actual) ? `auto → ${actual}`
              : (want === "auto") ? "auto" : want;
  return `<div class="cfgrow"><span class="rowlabel">Source</span>${sel}` +
    bridgeIcon(hostId, h.bridge) +
    `<span class="qmeta">${esc(b.ip || p.hsb_ip || "address unknown")} · camera ` +
      `${esc(b.sensor_number ?? p.expander ?? "?")} · ${esc(tport)}</span>` +
    `<button class="gearbtn tip" onclick="openSourceCfg(${hostId})" data-tip="` +
      `Manual override: the bridge address and the camera.&#10;` +
      `Both are detected automatically — this is for a bridge that cannot be reached, or a ` +
      `value you know to be right when detection disagrees.">⚙</button>` +
    ((h.bridge && h.bridge.moved)
      ? `<span class="rflag bad" title="The bridge now answers at ${esc(h.bridge.ip)}, not ` +
        `${esc(h.bridge.previous_ip || "(unset)")} — the cable moved. The camera was updated to ` +
        `match; check it under ⚙ if frames do not arrive.">CABLE MOVED</span>`
      : ``) +
    `</div>`;
}

/*
 * The one thing the Source row shows about a sensor bridge: did detection work.
 *
 * Four outcomes rather than the obvious two. "Found it" and "found it, but it is not the clock
 * source" are both successful DETECTIONS and completely different situations to be in -- the
 * second one means the source/host clock evidence is weaker. Neither state promotes the HSB
 * source-to-memory observation to qualified latency; collapsing them still hides useful evidence.
 */
function bridgeIcon(hostId, b) {
  const wrap = (cls, glyph, tip) =>
    `<span class="srcstate ${cls} tip" data-tip="${esc(tip).replace(/\n/g, "&#10;")}">${glyph}</span>`;
  if (!b || b.status === "detecting") {
    return wrap("busy", "◐",
      `Asking the bridge who it is. Takes about ten seconds — it listens for the bridge's own ` +
      `announcement inside the hololink container.`);
  }
  if (b.status !== "ok") {
    return wrap("bad", "✕",
      `No bridge answered on this host's link.\n` +
      `Nothing announced itself on ${b.iface || "any interface"} — the cable is out, the ` +
      `bridge is powered down, or this machine is not cabled to one at all.\n` +
      `This host cannot capture from a sensor bridge until that is fixed.`);
  }
  const who = `${b.board || "bridge"} at ${b.ip || "?"}\n` +
    `MAC ${b.mac || "?"}\nserial ${b.serial || "?"}\n` +
    `camera ${b.sensor_number ?? "?"}\n`;
  if (b.serving === true) {
    return wrap("ok", "✓", who +
      `PTP: this bridge is taking its clock from THIS host (${b.rate}/s delay requests).\n` +
      `This is supporting clock evidence only: HSB Source to Memory remains an ` +
      `EXPERIMENTAL cross-clock observation because t1 receiver semantics are unresolved.`);
  }
  if (b.serving === false) {
    return wrap("warn", "!", who +
      `PTP: the bridge is NOT taking its clock from this host — zero delay requests.\n` +
      `It has one PTP client bound to one port. Whichever host is cabled there owns the board's ` +
      `clock; everyone else measures their own arrival times against it. If no host is on that ` +
      `port, the bridge has no time at all and t0 is a counter since reset.&#10;` +
      `Critical Path and its two hand-off diagnostics remain same-host-clock observations; ` +
      `Sensor Readout remains same-FPGA-clock. AI accepted-work timing is topology-local. ` +
      `Source to Memory remains experimental in either PTP state. ` +
      `Fix the cabling to improve clock evidence, not to promote it to qualified latency.`);
  }
  return wrap("ok", "✓", who +
    `PTP: could not tell — pmc did not answer (ptp4l ${b.ptp4l || "?"}, or no passwordless ` +
    `sudo). That says nothing about the bridge.`);
}

/*
 * Manual override, behind the gear.
 *
 * Deliberately not on the row. Both values are detected, and an input box on the main line
 * invites typing an address the machine already knows -- which is how this started, and why the
 * address was being maintained by hand at all.
 */
function openSourceCfg(hostId) {
  srcCfgBegin(hostId, "hsb");
  const p = profileOf(hostId) || {};
  // What this host's sensor is and what it can be asked to do. Empty on a host whose profile
  // predates the sensor block, in which case the controls simply do not appear -- which is the
  // right failure: an absent control is honest, a control that writes nowhere is not.
  const sensor = p.sensor || {};
  const sp = sensor.spec || {};
  const d = (ui[hostId] || {}).desired || {};
  const b = (last[hostId] || {}).bridge || {};
  const el = document.getElementById("srccfg");
  // Labels carry their explanation on hover rather than as body text. Everything in here is
  // already detected, so the panel is a place you visit knowing what you came for -- prose would
  // be read once and then be in the way every time after.
  el.innerHTML =
    `<div class="srcpanel">` +
      `<h4>HSB Config</h4>` +
      `<div class="srcrow"><i class="tip" data-tip="` +
        `Address of the sensor bridge on this host's link.&#10;` +
        `Detected automatically — the bridge broadcasts it. Type one only when it cannot be ` +
        `reached.">Bridge IP</i>` +
        `<input class="txt" id="cfg-ip" value="${esc(p.hsb_ip || "")}" placeholder="detected" ` +
          `oninput="srcDirty()"></div>` +
      `<div class="srcrow"><i class="tip" data-tip="` +
        `Which ingest carries frames from the bridge.&#10;` +
        `auto — the fastest this machine can actually do right now: RDMA if a device is present, ` +
        `sockets otherwise. Cabling an RDMA NIC then changes a config value instead of needing a ` +
        `rebuild, which is why it is the default.&#10;` +
        `roce — RDMA. sockets — the same stream over UDP, available anywhere.&#10;` +
        `coe — Camera-over-Ethernet. On THIS bench the bridge has never emitted a single CoE ` +
        `frame (host stack verified end to end, -110 ETIMEDOUT, hw_write_idx=0), which is why ` +
        `auto never picks it. Selecting it is how you retest that, not how you get frames.&#10;` +
        `A SETTING, not cabling: it is captured when you register an experiment, so two points can ` +
        `differ by transport alone.">Transport</i>` +
        `<select class="sel" onchange="setIngest(${hostId},'transport',this.value)">` +
        [["auto", "auto — best available"], ["roce", "RoCE (RDMA)"],
         ["sockets", "UDP sockets"], ["coe", "CoE — never seen a frame here"]].map(([v, t]) =>
          `<option value="${v}"${v === d.transport ? " selected" : ""}>${t}</option>`).join("") +
        `</select></div>` +
      // SENSOR IMAGE CONTROLS, rendered from what the SERVER says this sensor supports.
      //
      // The options and their labels come from platform_profile.SENSORS, not from a list here.
      // "gain 4 means x4" is a reviewed, measured sensor fact in the benchmark request contract; facts
      // belong in the reviewed table with their reasoning, not as magic numbers in a dropdown --
      // and a different sensor then changes one dict rather than this file.
      //
      // Only controls the sensor actually offers appear. Exposure and analog gain are marked
      // cli_only for the IMX274 because nobody has measured what useful values look like, and
      // offering a dropdown of guesses would present a guess as a measurement.
      ((sp.digital_gain && sp.digital_gain.options)
        ? `<div class="srcrow"><i class="tip" data-tip="` +
            `${esc(sp.digital_gain.note || "")}&#10;&#10;` +
            `A SETTING, not cabling: captured when you register an experiment, so two points can ` +
            `differ by gain alone.">${esc(sp.digital_gain.label || "Digital gain")}</i>` +
          `<select class="sel" onchange="setIngest(${hostId},'hsb_digital_gain',+this.value)">` +
          sp.digital_gain.options.map(([v, t]) =>
            `<option value="${v}"${v === (d.hsb_digital_gain ?? sensor.digital_gain)
              ? " selected" : ""}>${esc(t)}</option>`).join("") +
          `</select></div>`
        : ``) +
      `<div class="srcrow"><i class="tip" data-tip="` +
        `Which of the bridge's camera ports is enabled (expander_configuration).&#10;` +
        `Detected as ${esc(b.sensor_number ?? "—")} for the bridge on this link.&#10;` +
        `Getting it wrong is SILENT: the link comes up, PTP converges, the receiver starts, and ` +
        `no frames ever arrive.">Camera</i>` +
        `<input class="txt num" id="cfg-exp" type="number" min="0" max="7" ` +
          `value="${p.expander === null || p.expander === undefined ? 0 : p.expander}" ` +
          `oninput="srcDirty()"></div>` +
      `<div class="srcbtns">` +
        `<button class="pagebtn" onclick="srcDetect(${hostId})" id="cfg-detect">Detect</button>` +
        `<span class="spacer"></span>` +
        `<button class="pagebtn go" onclick="srcSave(${hostId})" id="cfg-save" disabled>Save` +
        `</button>` +
        `<button class="pagebtn" onclick="closeSourceCfg()">Close</button></div></div>`;
  el.hidden = false;
}

/*
 * The webcam's detection state. Same four-way split as the bridge's, for the same reason: two of
 * these are successful detections and completely different situations to be in.
 */
function cameraIcon(hostId, c) {
  const p = profileOf(hostId) || {};
  const v = p.video || {};
  const want = `${v.format} ${v.width}x${v.height}@${v.fps}`;
  const wrap = (cls, glyph, tip) =>
    `<span class="srcstate ${cls} tip" data-tip="${tip}">${glyph}</span>`;
  if (!c || c.status === "detecting") {
    return wrap("busy", "◐", `Asking the machine which video device captures, and what modes it ` +
                             `offers.`);
  }
  if (c.status !== "ok") {
    return wrap("bad", "✕",
      `No capture device on this machine.&#10;` +
      `Nothing under /dev/video* enumerates a capture mode — the camera is unplugged, or this ` +
      `host has none. It cannot run the USB front-end until that is fixed.`);
  }
  const nodes = (c.nodes || []).map(n => n.device).join(", ") || "?";
  const who = `${esc(c.card || "camera")} on ${esc(c.device)}&#10;` +
    `nodes present: ${esc(nodes)} — only one of them captures, which is why this is detected&#10;`;
  if (c.supported === false) {
    const best = (c.modes || [])[0];
    return wrap("warn", "!", who +
      `The configured mode ${esc(want)} is NOT one this camera offers.&#10;` +
      (best ? `Best available: ${esc(best.fourcc)} ${best.width}x${best.height}@${best.fps}.&#10;`
            : ``) +
      `This does not fail loudly — capture falls back, and the webcam quietly becomes the slowest ` +
      `stage in a pipeline that exists to measure the GPU. Set a supported mode under ⚙.`);
  }
  if (c.supported === true) {
    return wrap("ok", "✓", who + `Configured mode ${esc(want)} is supported.`);
  }
  return wrap("ok", "✓", who +
    `Could not check the mode: v4l2-ctl is not installed on this host, so the format list could ` +
    `not be read. The device itself was found.`);
}

function openCamCfg(hostId) {
  // Not re-snapshotted when camDetect() redraws the panel: that would make the detected mode
  // the new baseline, so Close would keep it. Detection fills the form; Save commits it.
  if (!srcCfgUndo || srcCfgUndo.hostId !== hostId) srcCfgBegin(hostId, "usb");
  const p = profileOf(hostId) || {};
  const v = p.video || {};
  const c = (last[hostId] || {}).camera || {};
  // Offer what the camera SAYS it can do rather than a free-text box: the whole point of detecting
  // the mode list is that an unsupported combination is accepted silently by capture.
  const modes = (c.modes || []);
  const d = (ui[hostId] || {}).desired || {};
  const cur = `${d.video_format}|${d.video_width}|${d.video_height}|${d.video_fps}`;
  const opts = modes.map(m => {
    const val = `${m.fourcc}|${m.width}|${m.height}|${m.fps}`;
    return `<option value="${val}"${val === cur ? " selected" : ""}>` +
           `${m.fourcc} ${m.width}×${m.height} @${m.fps}</option>`;
  }).join("");
  const el = document.getElementById("srccfg");
  el.innerHTML =
    `<div class="srcpanel">` +
      `<h4>USB Camera Config</h4>` +
      `<div class="srcrow"><i class="tip" data-tip="` +
        `Which /dev/videoN to capture from.&#10;` +
        `Detected: a UVC camera exposes several nodes with the SAME name and only one of them ` +
        `enumerates capture modes, so this cannot be answered by looking.">Device</i>` +
        `<select class="sel" id="cfg-dev">` +
          ((c.nodes || []).length
            ? c.nodes.map(n => `<option value="${esc(n.device)}"` +
                `${n.device === v.device ? " selected" : ""}>${esc(n.device)} — ` +
                `${esc(n.name)}</option>`).join("")
            : `<option selected>${esc(v.device || "/dev/video0")}</option>`) +
        `</select></div>` +
      `<div class="srcrow"><i class="tip" data-tip="` +
        `Pixel format, resolution and frame rate.&#10;` +
        `Only modes this camera reports are offered — an unsupported combination does not fail, ` +
        `it silently falls back, and on the C615 that is 30 fps versus 5.">Mode</i>` +
        `<select class="sel" onchange="setIngest(${hostId},'vmode',this.value)">` +
          (opts || `<option selected>${esc(v.format)} ${v.width}×${v.height} @${v.fps}` +
                   ` (not enumerated)</option>`) +
        `</select></div>` +
      `<div class="srcbtns">` +
        `<button class="pagebtn" onclick="camDetect(${hostId})" id="cfg-camdetect">Detect` +
        `</button>` +
        `<span class="spacer"></span>` +
        `<button class="pagebtn go" onclick="camSave(${hostId})" id="cfg-save" disabled>Save` +
        `</button>` +
        `<button class="pagebtn" onclick="closeSourceCfg()">Close</button></div>` +
    `</div>`;
  el.hidden = false;
  // Only the DEVICE arms Save now -- it is cabling. The mode is a staged setting and applies on the
  // next start, like every other ingest setting.
  const dev = document.getElementById("cfg-dev");
  if (dev) dev.onchange = srcDirty;
}

async function camSave(hostId) {
  return runUiAction("Camera settings were not saved", async () => {
    const dev = document.getElementById("cfg-dev").value;
    const d = (ui[hostId] || {}).desired || {};
    // The capture MODE is saved here too, not just the device node. It has always had a home in the
    // registry -- nothing in the UI ever wrote to it, so picking MJPG 1080p30 held until the next
    // reload and then quietly reverted to whatever was stored. On the C615 that is the difference
    // between 30 fps and 5, i.e. the webcam silently becoming the slowest stage measured.
    const res = await hostsApi({op: "update", host_id: hostId, video_device: dev,
                                video_format: d.video_format, video_width: d.video_width,
                                video_height: d.video_height, video_fps: d.video_fps});
    const btn = document.getElementById("cfg-save");
    if (res && res.profile && last[hostId]) last[hostId].profile = res.profile;
    srcCfgCommit();
    if (btn) { btn.textContent = "Saved"; btn.disabled = true; }
    if (panes[hostId]) panes[hostId].lastCtlKey = null;
    refresh(hostId);
  });
}

async function camDetect(hostId) {
  const btn = document.getElementById("cfg-camdetect");
  if (btn) { btn.disabled = true; btn.textContent = "Detecting…"; }
  return runUiAction("Camera detection failed", async () => {
    try {
      const res = await hostsApi({op: "probe_camera", host_id: hostId});
      if (res && res.profile && last[hostId]) last[hostId].profile = res.profile;
      if (res && res.camera && last[hostId]) last[hostId].camera = res.camera;
      if (panes[hostId]) panes[hostId].lastCtlKey = null;
      openCamCfg(hostId);          // redraw the panel with the modes it just learned
      // AFTER the redraw: that rebuilt the button, so arming it before would be undone. Detection
      // filled the form and wrote nothing; Save is what commits.
      if (res && res.camera && res.camera.device) srcDirty();
      refresh(hostId);
    } finally {
      const current = document.getElementById("cfg-camdetect");
      if (current) { current.disabled = false; current.textContent = "Detect"; }
    }
  });
}

/*
 * Synthetic front-end config. Geometry, frame rate, and transport are independent measurement
 * axes. Nothing here is detected -- there is no hardware to ask -- so unlike the other two
 * panels these are the source of truth, not an override.
 */
// Resolutions offered for the synthetic source, chosen to span the range that matters: a 4K-Bayer
// equivalent at the top (the HSB puts 16.6 MB on the wire), 1080p as the default, and small ones
// where the transport rather than the payload is what you are looking at.
const SIM_RES = [[640, 480], [1280, 720], [1920, 1080], [2560, 1440], [3840, 2160]];

function openSimCfg(hostId) {
  srcCfgBegin(hostId, "sim");
  const p = profileOf(hostId) || {};
  const d = (ui[hostId] || {}).desired || {};
  const sim = p.sim || {};
  const el = document.getElementById("srccfg");
  el.innerHTML =
    `<div class="srcpanel">` +
      `<h4>Simulated Source Config</h4>` +
      `<div class="srcrow"><i class="tip" data-tip="` +
        `What carries the manufactured frame into GPU memory.&#10;` +
        `memory — filled straight into device memory: the floor, no copy and no syscall&#10;` +
        `pcie — pinned host memory then H2D: the staging copy every non-RDMA front-end pays&#10;` +
        `udp / tcp — loopback, so the kernel network stack is inside the measured span&#10;` +
        `These four are directly comparable with each other on one machine. They are NOT ` +
        `comparable with a sensor bridge: there is no lens, exposure or readout here.">Transport` +
      `</i><select class="sel" onchange="setIngest(${hostId},'sim_transport',this.value)">` +
        ["memory", "pcie", "udp", "tcp"].map(v =>
          `<option value="${v}"${v === d.sim_transport ? " selected" : ""}>${v} — ` +
          `${esc(SIM_HOW[v])}</option>`).join("") +
      `</select></div>` +
      // ONE dial for size, not two. Payload is width x height x 4 -- there is only one quantity
      // here, and offering both a resolution and a byte count meant two controls for it where one
      // silently overrode half the other. Resolution is the better of the two: it is what a frame
      // IS, it is what the downstream kernels operate on, and it is the unit every other
      // front-end is described in, so "sim at 1920x1080" is comparable with "webcam at
      // 1920x1080". (--sim-bytes survives as a CLI convenience for scripting a sweep.)
      `<div class="srcrow"><i class="tip" data-tip="` +
        `Frame geometry. The payload is width × height × 4 (RGBA), shown beside it.&#10;` +
        `A SETTING, not cabling: captured when you register an experiment, so a payload sweep is a ` +
        `column of rows rather than a setting you keep changing by hand.">Resolution</i>` +
        `<select class="sel" onchange="setIngest(${hostId},'simres',this.value)">` +
        SIM_RES.map(([w, hh]) =>
          `<option value="${w}x${hh}"${w === d.sim_width && hh === d.sim_height ? " selected" : ""}>` +
          `${w}×${hh} — ${(w * hh * 4 / 1048576).toFixed(1)} MB</option>`).join("") +
        `</select></div>` +
      `<div class="srcrow"><i class="tip" data-tip="` +
        `Generated frame rate in frames per second.&#10;` +
        `This sets both how often the synthetic source produces a frame and the latency deadline ` +
        `(1000 ÷ FPS ms). For example, 60 FPS gives a 16.67 ms budget and 30 FPS gives a ` +
        `33.33 ms budget.&#10;` +
        `A SETTING, not cabling: Save makes it this host's default, while registering an ` +
        `experiment captures the exact staged value.">FPS</i>` +
        `<input class="runtime-num wide" type="number" min="1" max="1000" step="any" ` +
        `value="${d.sim_fps ?? sim.fps ?? 60}" ` +
        `onchange="setSimFps(${hostId},this)" ` +
        `aria-label="Simulated source frames per second"></div>` +
      // THIRD axis, and only meaningful on the socket transports -- so it is shown only there
      // rather than greyed out on memory/pcie, where it would invite the question "what does a
      // datagram size mean with no datagrams".
      //
      // It exists because 8 KB was a magic number with no claim behind it. What this actually
      // decides is how many syscalls a frame costs, which is what separates per-CALL overhead
      // from per-BYTE cost -- and "the whole frame in one piece" is a legitimate measurement, not
      // a degenerate one: it is the floor a socket path can reach, and the gap between it and a
      // small chunk IS the cost of packetisation.
      (d.sim_transport === "udp" || d.sim_transport === "tcp"
        ? `<div class="srcrow"><i class="tip" data-tip="` +
            `How much payload goes in ONE datagram (udp) or one write (tcp).&#10;` +
            `This decides how many syscalls a frame costs, so it separates per-call overhead ` +
            `from per-byte cost.&#10;` +
            `whole frame — one send. The floor for a socket path; unreachable on udp, whose ` +
            `datagrams cannot exceed 64 KB.&#10;` +
            `1472 B — the largest that fits a 1500-byte Ethernet MTU without IP fragmentation: ` +
            `the closest this gets to a real NIC.&#10;` +
            `8 KB — the old default. On loopback (MTU 65536) this is still ONE datagram, so it ` +
            `reproduces a similar NUMBER of sends per frame and nothing about fragmentation. A ` +
            `middle point, not a realistic one.">Chunk</i>` +
          `<select class="sel" onchange="setIngest(${hostId},'sim_chunk',+this.value)">` +
          [[0, "whole frame — one send"], [1472, "1472 B — one Ethernet MTU"],
           [8192, "8 KB — middle point"], [16384, "16 KB"], [65507, "64 KB — max datagram"]]
            .map(([v, t]) =>
              `<option value="${v}"${v === (d.sim_chunk ?? 8192) ? " selected" : ""}>${t}` +
              `</option>`).join("") +
          `</select></div>`
        : ``) +
      `<div class="srcbtns"><span class="spacer"></span>` +
        `<button class="pagebtn go tip" onclick="simSave(${hostId})" id="cfg-save" ` +
          `data-tip="Makes these this device's DEFAULTS, so it starts here next time.&#10;` +
          `The dials themselves already apply on the next Run — Save is about what this host ` +
          `reverts to, not about whether your change takes effect.">Save</button>` +
        `<button class="pagebtn" onclick="closeSourceCfg()">Close</button></div>` +
    `</div>`;
  el.hidden = false;
}

// Sim has no cabling to store, so Save means "these are this host's defaults". The staged settings
// drive the next Run either way; this is what the host comes back to.
async function simSave(hostId) {
  return runUiAction("Simulated-source settings were not saved", async () => {
    const d = (ui[hostId] || {}).desired || {};
    const res = await hostsApi({op: "update", host_id: hostId, sim_transport: d.sim_transport,
                                sim_width: d.sim_width, sim_height: d.sim_height,
                                sim_bytes: 0, sim_fps: d.sim_fps ?? 60,
                                sim_chunk: d.sim_chunk});
    const btn = document.getElementById("cfg-save");
    if (res && res.profile && last[hostId]) last[hostId].profile = res.profile;
    srcCfgCommit();
    if (btn) { btn.textContent = "Saved"; btn.disabled = true; }
    if (panes[hostId]) panes[hostId].lastCtlKey = null;
    refresh(hostId);
  });
}


/*
 * Set a staged ingest setting and mark the pane dirty.
 *
 * These do NOT go to /hosts like the cabling beside them. A registry value cannot be swept --
 * there is one per host, and registering an experiment captures this staged config, not the
 * registry -- so two experiments differing only by transport would be impossible. Staging them
 * means the Restart button lights up, the change lands on the next start, and the value travels
 * into any experiment registered afterwards.
 */
function setIngest(hostId, which, value) {
  const d = ui[hostId].desired;
  if (which === "vmode") {
    const [f, w, h, fps] = String(value).split("|");
    d.video_format = f; d.video_width = +w; d.video_height = +h; d.video_fps = +fps;
  } else if (which === "simres") {
    const [w, h] = String(value).split("x").map(Number);
    d.sim_width = w; d.sim_height = h;
  } else {
    d[which] = value;
  }
  // Arms Save. Changing one of these takes effect on the next Run either way -- that is what
  // staging means -- but every one of them now also has a home in the registry, so Save is what
  // decides whether the change is "for this run" or "how this machine is set up from now on".
  // Leaving the button greyed out made the second option look unavailable.
  srcDirty();
  if (panes[hostId]) panes[hostId].lastCtlKey = null;
  refresh(hostId);
}

// Keep the browser control aligned with the request/registry contract. `step="any"` deliberately
// permits camera-style rates such as 29.97 and 59.94 rather than rounding them to tenths.
function setSimFps(hostId, input) {
  let fps = Number(input.value);
  if (!Number.isFinite(fps)) fps = ui[hostId].desired.sim_fps ?? 60;
  fps = Math.min(1000, Math.max(1, fps));
  input.value = String(fps);
  setIngest(hostId, "sim_fps", fps);
}

/*
 * THE PANEL IS A FORM: Save applies, Close discards.
 *
 * The settings inside it stage into `desired` the instant a dropdown moves, which is what makes
 * the Restart button light up and what a registered experiment captures. But it also meant that
 * opening HSB Config, changing Transport, and closing WITHOUT saving left the change in force --
 * the panel had a Save button that visibly did nothing for that control, so the obvious reading
 * ("nothing I did counts until I press Save") was wrong in a way nothing on screen corrected.
 *
 * So the open call snapshots every staged key the panel can touch, and Close puts them back unless
 * Save committed. Staging still happens live -- the diagram and the pending-changes warning update
 * as you move a control, which is the point of previewing -- it is just undone if you back out.
 *
 * Keys are listed per panel rather than diffed generically: a generic diff would also revert
 * anything the DETECTION did while the panel was open, and detection writing into the form is the
 * one change in here that is not the user's.
 */
const SRCCFG_KEYS = {
  hsb: ["transport", "hsb_digital_gain"],
  usb: ["video_format", "video_width", "video_height", "video_fps"],
  sim: ["sim_transport", "sim_width", "sim_height", "sim_fps", "sim_chunk"],
};

let srcCfgUndo = null;   // {hostId, values} while a panel is open and uncommitted

function srcCfgBegin(hostId, which) {
  const d = (ui[hostId] || {}).desired || {};
  const values = {};
  for (const k of (SRCCFG_KEYS[which] || [])) values[k] = d[k];
  srcCfgUndo = {hostId, values};
}

// Called by every Save. After this, Close has nothing to put back.
function srcCfgCommit() { srcCfgUndo = null; }

function closeSourceCfg() {
  if (srcCfgUndo) {
    const u = ui[srcCfgUndo.hostId];
    if (u) Object.assign(u.desired, srcCfgUndo.values);
    const hid = srcCfgUndo.hostId;
    srcCfgUndo = null;
    if (panes[hid]) panes[hid].lastCtlKey = null;
    refresh(hid);
  }
  document.getElementById("srccfg").hidden = true;
}

/*
 * ONE Save per panel, on the last row beside Close, and green whenever it will do something.
 *
 * Armed by any modification from either direction -- typing, or pressing Detect. Detect used to
 * write the registry itself, which would leave this button enabled with nothing left to commit,
 * so the hand-pressed probe now only FILLS THE FORM and Save is the sole thing that writes.
 * Automatic detection still persists on its own: there is nobody there to press anything.
 *
 * Shared by both panels deliberately -- they ask different questions but the commit gesture is
 * the same, and two copies of "is there anything to save" is how one of them goes stale.
 */
function srcDirty() {
  const b = document.getElementById("cfg-save");
  if (b) { b.disabled = false; b.textContent = "Save"; }
}

async function srcSave(hostId) {
  return runUiAction("Sensor settings were not saved", async () => {
    const ip = document.getElementById("cfg-ip");
    const exp = document.getElementById("cfg-exp");
    const body = {op: "update", host_id: hostId};
    if (ip) body.hsb_ip = ip.value.trim();
    if (exp) body.expander = +exp.value;
    // The bridge's transport, saved as this host's default. Until it had a registry field there was
    // nowhere to put it, so the selector reset to `auto` on every page load.
    body.hsb_transport = ((ui[hostId] || {}).desired || {}).transport || "auto";
    const dg = ((ui[hostId] || {}).desired || {}).hsb_digital_gain;
    if (dg !== undefined) body.hsb_digital_gain = dg;
    const res = await hostsApi(body);
    const btn = document.getElementById("cfg-save");
    if (res && res.profile && last[hostId]) last[hostId].profile = res.profile;
    srcCfgCommit();
    // Stays "Saved" and disabled: there is genuinely nothing left to commit until something changes
    // again, and a button that re-arms itself after a moment invites a second pointless write.
    if (btn) { btn.textContent = "Saved"; btn.disabled = true; }
    if (panes[hostId]) panes[hostId].lastCtlKey = null;
    refresh(hostId);
  });
}
