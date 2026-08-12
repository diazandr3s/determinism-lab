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
function runtimeControlsHtml(hostId, d, cap) {
  const cfg = d.scheduling || (d.scheduling = defaultScheduling());
  const scheduler = cfg.scheduler || {};
  const ebs = scheduler.event_based || {};
  const greedy = scheduler.type === "greedy";
  const option = (value, label, selected, disabled = false) =>
    `<option value="${value}"${selected === value ? " selected" : ""}` +
    `${disabled ? " disabled" : ""}>${label}</option>`;
  const boolSelect = (value, handler) =>
    `<select class="sel runtime-bool" onchange="${handler}">` +
    option("1", "On", value ? "1" : "0") + option("0", "Off", value ? "1" : "0") +
    `</select>`;
  const policyOptions = (selected, deadline = false) =>
    option("other", "Normal (SCHED_OTHER)", selected) +
    option("fifo", "SCHED_FIFO", selected, !cap.rt) +
    option("rr", "SCHED_RR", selected, !cap.rt) +
    (deadline ? option("deadline", "SCHED_DEADLINE", selected, !cap.rt) : "");
  const group = (title, body, tip = "") =>
    `<div class="knobgroup"><div class="knobgroup-title${tip ? " tip" : ""}"` +
    `${tip ? ` data-tip="${tip}"` : ""}>${title}</div>${body}</div>`;
  const mini = (label, content, tip = "") =>
    `<div class="runtime-row"><span class="${tip ? "tip" : ""}"` +
    `${tip ? ` data-tip="${tip}"` : ""}>${label}</span><div>${content}</div></div>`;
  const rtNote = cap.rt ? "" :
    `<div class="runtime-note">RT policies are unavailable: no verified PREEMPT_RT kernel.</div>`;

  const qos = cfg.pm_qos_latency_us;
  const os = mini("PM-QoS", `<select class="sel" ` +
      `onchange="setPmQos(${hostId},this.value==='off'?'':0)">` +
      option("off", "Off", qos === null ? "off" : "target") +
      option("target", "Target", qos === null ? "off" : "target") + `</select>` +
      (qos === null ? "" : `<input class="runtime-num" type="number" min="0" max="1000000" ` +
        `value="${qos}" onchange="setPmQos(${hostId},this.value)" ` +
        `aria-label="PM-QoS latency microseconds"> µs`)) +
    `<div class="runtime-note">Process-scoped; no governor, sysctl, or boot mutation.</div>`;

  const schedulerHtml = mini("Scheduler", `<select class="sel" ` +
      `onchange="setSchedulerType(${hostId},this.value)">` +
      option("event_based", "EventBasedScheduler", scheduler.type) +
      option("greedy", "GreedyScheduler", scheduler.type) + `</select>`) +
    (greedy
      ? mini("Recheck", `<input class="runtime-num wide" type="number" min="0" max="60000" ` +
          `step="0.1" value="${scheduler.greedy.check_recession_period_ms}" ` +
          `onchange="setGreedyRecession(${hostId},this.value)"> ms`)
      : mini("Workers", `<input class="runtime-num" type="number" min="1" max="256" ` +
          `value="${ebs.worker_threads}" ` +
          `onchange="setEbsSetting(${hostId},'worker_threads',this.value,'number')">`) +
        mini("Queue stealing", boolSelect(ebs.queue_stealing,
          `setEbsSetting(${hostId},'queue_stealing',this.value)`)) +
        mini("Post-check fast path", boolSelect(ebs.worker_postcheck_fastpath,
          `setEbsSetting(${hostId},'worker_postcheck_fastpath',this.value)`)) +
        mini("Performance log", boolSelect(ebs.log_perf_stats,
          `setEbsSetting(${hostId},'log_perf_stats',this.value)`)));

  const dispatcher = cfg.dispatcher || {policy: "other", cpu: null};
  const dispatcherHtml = greedy ? `<div class="runtime-note">Available with EventBasedScheduler.</div>` :
    mini("Policy", `<select class="sel" ` +
      `onchange="setDispatcherSetting(${hostId},'policy',this.value)">` +
      policyOptions(dispatcher.policy) + `</select>`) +
    (dispatcher.policy === "other" ? "" : mini("Priority", `<input class="runtime-num" ` +
      `type="number" min="2" max="99" value="${dispatcher.priority}" ` +
      `onchange="setDispatcherSetting(${hostId},'priority',this.value)">`)) +
    mini("CPU", `<input class="runtime-num" type="number" min="0" max="65535" ` +
      `placeholder="any" value="${dispatcher.cpu ?? ""}" ` +
      `onchange="setDispatcherSetting(${hostId},'cpu',this.value)">`) + rtNote;

  const roleHtml = (name, label) => {
    const role = cfg.roles[name], deadline = role.deadline || {};
    const groupTip = name === "critical"
      ? "Source/receiver, Frame Prep, ROI or N-Body, and measurement recorder. Viewers are excluded."
      : "AI preprocessing, inference, and AI timing. Viewers are excluded.";
    return `<div class="runtime-role"><strong class="tip" data-tip="${groupTip}">${label}</strong>` +
      mini("Worker Pool", `<select class="sel" ${greedy ? "disabled" : ""} ` +
        `onchange="setRoleSetting(${hostId},'${name}','pool',this.value)">` +
        option("shared", "Shared", role.pool) +
        option("dedicated", "Dedicated", role.pool) + `</select>`,
        "Shared uses the general EBS workers. Dedicated gives this group its own workers; it does not pin CPUs.") +
      mini("Policy", `<select class="sel" ${greedy ? "disabled" : ""} ` +
        `onchange="setRoleSetting(${hostId},'${name}','policy',this.value)">` +
        policyOptions(role.policy, true) + `</select>`) +
      ((role.policy === "fifo" || role.policy === "rr")
        ? mini("Priority", `<input class="runtime-num" type="number" min="1" max="98" ` +
          `value="${role.priority}" ` +
          `onchange="setRoleSetting(${hostId},'${name}','priority',this.value)">`,
          "FIFO/RR priority. Keep it below the EBS dispatcher priority.") : "") +
      mini("Pin to CPU(s)", `<input class="runtime-cpus" type="text" ` +
        `placeholder="Unrestricted" ` +
        `${greedy || role.pool !== "dedicated" ? "disabled" : ""} ` +
        `value="${(role.cpu_set || []).join(",")}" ` +
        `onchange="setRoleSetting(${hostId},'${name}','cpu_set',this.value)">`,
        "Optional affinity for a Dedicated pool. Empty means unrestricted. Example: 7 or 7,8.") +
      (role.policy === "deadline" ? mini("Runtime / deadline / period µs",
        `<input class="runtime-num wide" type="number" min="1" value="${deadline.runtime_us}" ` +
        `onchange="setRoleSetting(${hostId},'${name}','runtime_us',this.value)"> / ` +
        `<input class="runtime-num wide" type="number" min="1" value="${deadline.deadline_us}" ` +
        `onchange="setRoleSetting(${hostId},'${name}','deadline_us',this.value)"> / ` +
        `<input class="runtime-num wide" type="number" min="1" value="${deadline.period_us}" ` +
        `onchange="setRoleSetting(${hostId},'${name}','period_us',this.value)">`) : "") + `</div>`;
  };

  const flowHtml = (name, label) => {
    const flow = cfg.branch_flow[name];
    return `<div class="runtime-role"><strong>${label}</strong>` +
      mini("Mode", `<select class="sel" ` +
        `onchange="setFlowSetting(${hostId},'${name}','mode',this.value)">` +
        option("backpressure", "Backpressure", flow.mode) +
        option("drop_new", "Drop New", flow.mode) +
        option("keep_latest", "Keep Latest", flow.mode) + `</select>`) +
      mini("Capacity", `<input class="runtime-num" type="number" min="1" max="64" ` +
        `${flow.mode === "keep_latest" ? "disabled" : ""} value="${flow.capacity}" ` +
        `onchange="setFlowSetting(${hostId},'${name}','capacity',this.value)">`) + `</div>`;
  };

  return group("OS / Kernel", os) + group("Holoscan Scheduler", schedulerHtml) +
    group("EBS Dispatcher", dispatcherHtml) +
    group("Operator Execution Groups", roleHtml("critical", "Critical") +
      roleHtml("ai", "AI") + rtNote,
      "Groups related operators for CPU scheduling. Changes apply on the next run.") +
    group("Branch Flow", flowHtml("critical", "Critical") + flowHtml("ai", "AI") +
      `<div class="runtime-note">Input stays MessageAvailable; each mode defines bounded output and queue semantics.</div>`);
}

async function srcDetect(hostId) {
  const btn = document.getElementById("cfg-detect");
  if (btn) { btn.disabled = true; btn.textContent = "Detecting…"; }
  const res = await hostsApi({op: "probe_bridge", host_id: hostId});
  if (res && res.bridge && last[hostId]) last[hostId].bridge = res.bridge;
  const found = res && res.probe && res.probe.bridge_ip;
  const sn = res && res.probe && res.probe.sensor_number;
  const ip = document.getElementById("cfg-ip");
  const exp = document.getElementById("cfg-exp");
  if (ip && found) ip.value = found;
  if (exp && typeof sn === "number") exp.value = sn;
  if (btn) { btn.disabled = false; btn.textContent = "Detect"; }
  if (found) srcDirty();     // the form changed; Save is what writes it
  if (panes[hostId]) panes[hostId].lastCtlKey = null;
  refresh(hostId);
}



function setSource(hostId, value) {
  hostsApi({op: "update", host_id: hostId, source: value}).then(res => {
    if (res && res.profile && last[hostId]) last[hostId].profile = res.profile;
    // The cached detection is deliberately kept across a front-end change -- sourceRow simply does
    // not draw it while the host is on USB. Switching back shows it again without a re-probe.
    if (panes[hostId]) panes[hostId].lastCtlKey = null;
    refresh(hostId);
  });
}



function isArtifactObserverApplication(applicationId) {
  const app = applicationById(applicationId);
  return !!(app && app.runner_adapter === "host-span-artifact");
}

const ARTIFACT_OBSERVER_EXPLANATION =
  "Observe only — start this app with its approved command; its newest finalized artifact appears here.";



function artifactObservationKey(h) {
  if (!h || h.runner_adapter !== "host-span-artifact") return null;
  return [h.run_id || "", h.manifest_status || "", h.manifest_error || ""].join("|");
}



function isArtifactObserverMode(hostId) {
  const u = ui[hostId];
  return !!(u && (u.forceArtifactObservation ||
    isArtifactObserverApplication(u.desired.application_id)));
}



function artifactApplicationOptions(h, d, distOk, invalidIdentity) {
  const currentArtifactId = h.runner_adapter === "host-span-artifact" ? h.application_id : null;
  const placeholder = invalidIdentity
    ? `<option value="" selected disabled>Rejected artifact · application unavailable</option>` : "";
  return placeholder + APPLICATIONS.map(app => {
    const artifactBacked = app.runner_adapter === "host-span-artifact";
    // This dashboard watches one newest finalized artifact per device. Another observe-only entry
    // is not a historical-data selector, so do not offer it unless it is the artifact on screen.
    const unavailableArtifact = artifactBacked && app.id !== currentArtifactId;
    const unavailableLauncher = !artifactBacked && app.topology === "distributed" && !distOk;
    const disabled = unavailableArtifact || unavailableLauncher;
    const selected = !invalidIdentity && d.application_id === app.id;
    const suffix = artifactBacked
      ? (unavailableArtifact ? " (no current artifact)" : " (observe only)") : "";
    return `<option value="${esc(app.id)}"${selected ? " selected" : ""}` +
      `${disabled ? " disabled" : ""}>${esc(app.label + suffix)}</option>`;
  }).join("");
}



function artifactObserverHtml(hostId, h, d, distOk) {
  const config = (h.effective_config && typeof h.effective_config === "object")
    ? h.effective_config : {};
  const qualification = (h.host_span_qualification &&
                         typeof h.host_span_qualification === "object")
    ? h.host_span_qualification
    : ((config.qualification && typeof config.qualification === "object")
       ? config.qualification : {});
  const manifestInvalid = h.manifest_status === "invalid";
  const status = manifestInvalid || qualification.status === "invalid" ? "invalid"
    : qualification.status === "experimental" ? "experimental" : "waiting";
  // A manifest failure means even a carried-over application_id is untrusted; the collector may
  // retain the previous run's ID solely so the rest of the host payload remains well formed.
  const currentApp = !manifestInvalid && h.runner_adapter === "host-span-artifact"
    ? applicationById(h.application_id) : null;
  const invalidIdentity = manifestInvalid;
  const runId = h.run_id || "not observed";
  const source = config.effective_source || "not available";
  const expected = Number.isInteger(config.expected_samples) ? config.expected_samples : null;
  const sampleStart = Number.isInteger(config.sample_start) ? config.sample_start : null;
  const recordCount = Number.isInteger(config.record_count) ? config.record_count : null;
  const valid = Number.isInteger(qualification.valid_records)
    ? qualification.valid_records : null;
  const invalid = Number.isInteger(qualification.invalid_records)
    ? qualification.invalid_records
    : (Number.isInteger(h.invalid_records) ? h.invalid_records : 0);
  const dropped = Number.isInteger(qualification.dropped_records)
    ? qualification.dropped_records
    : (Number.isInteger(h.host_span_dropped_records) ? h.host_span_dropped_records : 0);
  const sampleWindow = expected === null ? "not available"
    : `${expected} expected${sampleStart === null ? "" : ` · starts at ${sampleStart}`}` +
      `${recordCount === null ? "" : ` · ${recordCount} records`}`;
  const reason = qualification.reason || "";
  const manifestError = manifestInvalid ? (h.manifest_error || "manifest validation failed") : "";
  const appName = currentApp ? `${currentApp.label} · ${currentApp.id}`
    : (manifestInvalid ? "application identity unavailable" : "waiting for a finalized artifact");
  const statusText = status.toUpperCase();

  return `<section class="artifactobserver" aria-label="Finalized artifact observation">` +
    `<div class="artifactobserver-head">` +
      `<label><span>Application</span><select class="sel" ` +
        `aria-label="Artifact application or reference application" ` +
        `onchange="setApplication(${hostId}, this.value)">` +
        artifactApplicationOptions(h, d, distOk, invalidIdentity) + `</select></label>` +
      `<span class="artifactstatus ${status}" role="status">${statusText}</span>` +
    `</div>` +
    `<p class="artifactmode">Observe only. Measurements come from the newest finalized artifact ` +
      `discovered on this device; this dashboard cannot launch or stop the custom application.</p>` +
    `<dl class="artifactfacts">` +
      `<div><dt>Artifact app</dt><dd>${esc(appName)}</dd></div>` +
      `<div><dt>Run</dt><dd><code>${esc(runId)}</code></dd></div>` +
      `<div><dt>Source</dt><dd>${esc(source)}</dd></div>` +
      `<div><dt>Sample window</dt><dd>${esc(sampleWindow)}</dd></div>` +
      `<div><dt>Record outcomes</dt><dd>` +
        `${valid === null ? "—" : valid} valid · ${invalid} invalid · ${dropped} dropped</dd></div>` +
      `<div><dt>Manifest</dt><dd>${esc(h.manifest_status || "not observed")}</dd></div>` +
    `</dl>` +
    (reason ? `<p class="artifactreason"><b>${statusText}:</b> ${esc(reason)}</p>` : "") +
    (manifestError ? `<p class="artifacterror" role="alert"><b>Manifest error:</b> ` +
      `${esc(manifestError)}</p>` : "") +
    `<p class="artifactcatalog">Newest artifact only; older runs are not browsable here. ` +
      `After a catalog change, restart the dashboard and reload this page.</p>` +
  `</section>`;
}



function refresh(hostId) {
  const h = last[hostId], p = panes[hostId], u = ui[hostId];
  if (!h || !p) return;
  const ds = displayStatus(hostId, h);
  const running = ds === "live" || ds === "starting" || ds === "restarting";

  // big status next to the title — rebuilt only on change so the flashing animation persists
  const statusTip = ds === "failed"
    ? (u.runFailure || h.last_launch_error || "Run failed. Check Logs for details.") : "";
  if (p.lastStatus !== ds || p.lastStatusTip !== statusTip) {
    p.lastStatus = ds;
    p.lastStatusTip = statusTip;
    document.getElementById(`status-${hostId}`).outerHTML =
      `<span class="status ${ds}" id="status-${hostId}"` +
      `${statusTip ? ` title="${esc(statusTip)}"` : ""}>${STATUS_LABEL[ds]}</span>`;
    const td = document.getElementById(`tab-dot-${hostId}`);  // mirror onto the tab's status dot
    if (td) td.className = `tdot ${ds}`;
  }

  // No status tags: the buttons already show every setting, and a raw dropped-frame counter
  // next to the title was more confusing than useful.
  if (p.lastTagKey !== "") {
    p.lastTagKey = "";
    document.getElementById(`tags-${hostId}`).innerHTML = "";
  }

  // Sticky config: buttons mutate `desired` only. The primary action is Start when offline and
  // Restart when running; Restart is enabled only when there are unapplied changes (dirty).
  const d = u.desired;
  // A finalized host-span artifact identifies the application whose measurements are on screen.
  // Reflect a NEW observed artifact once, without fighting a later deliberate selection in the
  // dropdown on every stream tick. An invalid artifact may not have a trusted application ID, so
  // its runner contract forces the truthful observer view until the user deliberately selects a
  // launchable application. Launchable apps retain the existing staged-config behaviour.
  const observedApplicationId = typeof h.application_id === "string" ? h.application_id : null;
  const observedArtifactKey = artifactObservationKey(h);
  if (u.observedArtifactKey !== observedArtifactKey) {
    u.observedArtifactKey = observedArtifactKey;
    const observedApplication = applicationById(observedApplicationId);
    if (observedArtifactKey && h.manifest_status !== "invalid" && observedApplication &&
        observedApplication.runner_adapter === "host-span-artifact") {
      d.application_id = observedApplication.id;
      d.distributed = observedApplication.topology === "distributed";
      u.applied.application_id = observedApplication.id;
      u.applied.distributed = d.distributed;
      u.forceArtifactObservation = false;
    } else if (observedArtifactKey && h.manifest_status === "invalid") {
      u.forceArtifactObservation = true;
    } else if (!observedArtifactKey) {
      u.forceArtifactObservation = false;
    }
  }
  const cap = caps(hostId);
  if (!cap.greenctx) d.greenctx = false;  // knob unavailable on this machine -> never enable/send k3
  // Probe wins; the static table only covers the gap before the first probe lands.
  const distOk = (h.distributed_built === null || h.distributed_built === undefined)
    ? cap.distributed : h.distributed_built;
  let selectedApp = applicationById(d.application_id) || applicationForTopology(!!d.distributed);
  if (selectedApp) {
    d.application_id = selectedApp.id;
    d.distributed = selectedApp.topology === "distributed";
  }
  let observeOnly = !!(u.forceArtifactObservation ||
    (selectedApp && selectedApp.runner_adapter === "host-span-artifact"));
  if (!distOk && d.distributed && !observeOnly) {
    const fallback = APPLICATIONS.find(app =>
      app.runner_adapter !== "host-span-artifact" && app.topology !== "distributed");
    if (fallback) {
      selectedApp = fallback;
      observeOnly = false;
      d.application_id = fallback.id;
      d.distributed = false;
    }
  }
  const dirty = isDirty(u);
  // ONE label, always "Run". It was "Start" then "Restart", which made the same button look like
  // two different actions and made the fixed width necessary in the first place -- and "Restart"
  // is misleading anyway: what it does is run the pipeline with whatever is currently staged,
  // whether or not something is already running.
  const primaryLabel = "Run";
  const primaryEnabled = !observeOnly && (running ? dirty : true);
  const primaryCls = running ? (dirty ? "btn restart pending" : "btn restart") : "btn start";
  // Requested state and observed service state are deliberately separate. The button stages what
  // the next run will use; the probe is evidence of what the machine is doing right now.
  const gdmState = h.graphics_enabled === true ? "active"
    : h.graphics_enabled === false ? "inactive" : "unknown";
  const hasDisplay = (profileOf(hostId) || {}).has_display !== false;
  const gfxOff = d.graphical_desktop === false;
  const sec = u.sections || (u.sections = {cfg: false, knobs: false});
  // NOTE: d.bodies is deliberately NOT in ctlKey — rebuilding the row mid-drag would destroy
  // the slider. setBodies() updates the label live and refreshes only on release. critical_sms
  // IS included: its exact input applies through Set and must rebuild the label and coarse slider
  // even when the panel was already dirty before Set was pressed.
  // The Source row's inputs are in here too, so a probe result or a re-cabling repaints them.
  // They are REGISTRY values rather than staged config, so they change from outside this tick --
  // without them the row would keep showing the old bridge until something else happened to move.
  const cabling = profileOf(hostId) || {};
  const artifactSummaryKey = observeOnly ? JSON.stringify({
    run_id: h.run_id, runner_adapter: h.runner_adapter, application_id: h.application_id,
    manifest_status: h.manifest_status, manifest_error: h.manifest_error,
    artifact_finalized: h.artifact_finalized, qualification: h.host_span_qualification,
    invalid_records: h.invalid_records, dropped_records: h.host_span_dropped_records,
    source: (h.effective_config || {}).effective_source,
    expected_samples: (h.effective_config || {}).expected_samples,
    sample_start: (h.effective_config || {}).sample_start,
    record_count: (h.effective_config || {}).record_count,
  }) : "";
  const ctlKey = `${d.load}|${d.cam}|${d.depth}|${d.application_id}|${d.distributed}|${d.mps}|${d.greenctx}`
               + `|${d.kernel}|${d.critical_sms}|${d.ai_size}|${d.ai_model}|${d.igpu}|${ds}|${dirty}|${gdmState}`
               + `|${JSON.stringify(d.scheduling)}`
               + `|${d.graphical_desktop}|${hasDisplay}`
               + `|${cabling.source}|${cabling.hsb_ip}|${cabling.expander}`
               + `|${JSON.stringify(cabling.video || null)}`
               + `|${JSON.stringify(h.bridge || null)}|${JSON.stringify(h.camera || null)}`
               + `|${observeOnly}|${artifactSummaryKey}`;
  if (p.lastCtlKey !== ctlKey) {
    p.lastCtlKey = ctlKey;
    // opt: {disabled, tip}. `tip` renders as an instant hover panel (see .tip in CSS).
    // Only carry the .tip class when there is actually a tip — otherwise the hover panel
    // renders as an empty box (content: attr(data-tip) on a missing attribute).
    const tog = (which, label, on, cls, opt = {}) =>
      `<button class="btn toggle ${opt.tip ? "tip " : ""}${on ? cls : ""}${opt.disabled ? " ph" : ""}" ` +
      `${opt.disabled ? "disabled" : ""} ${opt.tip ? `data-tip="${opt.tip}"` : ""} ` +
      `onclick="toggle(${hostId},'${which}')">` +
      // No ON/OFF suffix: the colour already says it. Disabled controls keep "N/A" because
      // "unavailable on this machine" is not something colour alone conveys.
      `${label}${opt.disabled ? ": N/A" : ""}</button>`;
    const vizTip = (what) => !hasDisplay
      ? {disabled: true, tip: "No usable display is configured for viewers on this device."}
      : gfxOff
      ? {disabled: true, tip: "Viewers require Graphical Desktop ON for this run."}
      : {tip: `Opens a Holoviz window on the machine showing ${what}.&#10;` +
              `Recorded GDM desktop service state: ${gdmState}. This service state does not prove ` +
              `X/Wayland or Holoviz viewer readiness.&#10;` +
              `A viewer can perturb benchmark results if it shares the measurement GPU. Detected ` +
              `GPU inventory does not establish where the viewer renders; verify placement ` +
              `separately.`};
    const row = (label, ...items) =>
      `<div class="cfgrow"><span class="rowlabel">${label}</span>${items.join("")}</div>`;
    const applicationChoices = APPLICATIONS.filter(app =>
      app.id !== "critical-path-distributed" &&
      (app.runner_adapter !== "host-span-artifact" ||
       (h.runner_adapter === "host-span-artifact" && h.application_id === app.id)));
    const applicationRow = applicationChoices.length > 1 ? row("Application",
      `<select class="sel tip" onchange="setApplication(${hostId}, this.value)" ` +
      `data-tip="Selects the Holoscan application. The Distributed knob selects the topology ` +
      `of the standard Critical Path application.">` +
      applicationChoices.map(app => {
        const optionObserveOnly = app.runner_adapter === "host-span-artifact";
        const disabled = (!optionObserveOnly && app.topology === "distributed" && !distOk) ||
          (optionObserveOnly &&
           !(h.runner_adapter === "host-span-artifact" && h.application_id === app.id));
        const selected = d.application_id === app.id ||
          (app.id === "critical-path" && d.application_id === "critical-path-distributed");
        return `<option value="${esc(app.id)}"${selected ? " selected" : ""}` +
          `${disabled ? " disabled" : ""}>${esc(app.label)}` +
          `${optionObserveOnly
            ? (disabled ? " (no current artifact)" : " (observe only)") : ""}</option>`;
      }).join("") + `</select>`) : "";

    const controls = document.getElementById(`controls-${hostId}`);
    if (observeOnly) {
      controls.innerHTML = artifactObserverHtml(hostId, h, d, distOk);
    } else {
      controls.innerHTML =
      // ================= left column: pipeline configuration =================
      `<details class="ctlsec"${sec.cfg ? " open" : ""} ` +
      `ontoggle="setSection(${hostId},'cfg',this.open)">` +
      `<summary>App Configuration</summary><div class="ctlrows">` +
      applicationRow +
      row("Graphical Desktop",
        `<button class="btn toggle tip ${d.graphical_desktop !== false ? "knob-on" : ""}" ` +
        `onclick="toggle(${hostId},'graphical_desktop')" ` +
        `data-tip="Stages the desktop state for the next Run or registered experiment. ` +
        `OFF temporarily stops GDM before the application starts. Stop, failure, or benchmark ` +
        `completion always restores GDM ON. This does not change the device immediately." ` +
        `aria-label="Graphical Desktop ${d.graphical_desktop !== false ? "ON" : "OFF"}">` +
        `${d.graphical_desktop !== false ? "ON" : "OFF"}</button>` +
        `<span class="gdmstate ${gdmState}">Device now: ${gdmState}</span>`) +
      row("Viewers",
        tog("cam", "Camera", d.cam, "cam-on", vizTip("the live camera feed")),
        tog("depth", "Depth Map", d.depth, "depth-on",
            vizTip("the Depth Anything output (requires the AI workload)"))) +

      sourceRow(hostId) +

      row("Critical Workload",
        `<select class="sel tip" onchange="setKernel(${hostId}, this.value)" data-tip="` +
        `What runs on the critical path between frame-received and result-ready. The measurement ` +
        `is identical for all three, so they are directly comparable.&#10;` +
        `Off — no compute (bare pipeline floor).&#10;` +
        `ROI Mean — 128² reduction, GPU-trivial (~1.2 ms total).&#10;` +
        `N-Body — all-pairs N² physics step, seeded from the camera frame; the tunable option (light at 16k, over-budget at 256k).">` +
          KERNELS.map(([v, l]) =>
            `<option value="${v}"${d.kernel === v ? " selected" : ""}>${l}</option>`).join("") +
        `</select>`,
        d.kernel === "nbody"
          ? `<span class="slider tip" data-tip="` +
            `Body count. Work is N² interactions, so latency roughly QUADRUPLES when you double N.&#10;` +
            `Measured on the T7000 dGPU (no load): 16k≈1.6 ms · 32k≈1.9 · 64k≈3.8 · 128k≈9.8 ms.&#10;` +
            `Past ~160k the 16.7 ms frame budget is exceeded and latency collapses (196k≈102 ms) ` +
            `with frames dropped — that over-budget region is deliberately reachable.">` +
            `bodies <input type="range" min="${BODIES_MIN}" max="${BODIES_MAX}" ` +
            `step="${BODIES_STEP}" value="${d.bodies}" ` +
            `oninput="setBodies(${hostId}, this.value, false)" ` +
            `onchange="setBodies(${hostId}, this.value, true)">` +
            `<b id="bodies-lbl-${hostId}">${fmtK(d.bodies)}</b></span>`
          : "") +

      row("AI Workload",
        // ONE control, not a toggle plus a picker. "off" is just another entry in the model
        // list, which removes a state that could be expressed but never meant anything -- the
        // antagonist switched off while a model sat selected beside it.
        `<select class="sel tip" onchange="setAiModel(${hostId}, this.value)" data-tip="` +
        `The antagonist: Depth Anything V3 (Apache-2.0) on the same GPU as the critical path, ` +
        `whose contention the determinism knobs are meant to contain.&#10;` +
        `It is deliberately SOFT real-time — fed from the camera fan-out at 60 fps, so it should ` +
        `keep up, but a miss degrades only its own output. The critical path is the HARD ` +
        `real-time one. Raise the resolution until the AI branch misses its deadline while the ` +
        `critical path holds; that contrast is the point.&#10;&#10;` +
        `BASE (120M) is the heavier load and the default; on an integrated GPU it is over budget ` +
        `at mid resolutions, which is a legitimate thing to show.&#10;` +
        `SMALL (80M) demonstrates a pipeline that is genuinely contended and still holding its ` +
        `deadline — usually the more useful message on an iGPU.&#10;` +
        `Both are installed on every machine, built for that machine's GPU, so the comparison ` +
        `stays like for like. LARGE/GIANT are CC-BY-NC and not shipped.&#10;` +
        `Off also drops the depth view, which has nothing to show without this branch.">` +
          `<option value="off"${d.load ? "" : " selected"}>AI Workload: OFF</option>` +
          (h.ai_models || AI_MODEL_IDS).map(m =>
            `<option value="${m}"${d.load && d.ai_model === m ? " selected" : ""}>` +
            `${AI_MODEL_LABELS[m] || m}</option>`).join("") +
        `</select>`,
        `<select class="sel tip" onchange="setAiSize(${hostId}, this.value)" data-tip="` +
        `AI input resolution — the antagonist's intensity dial.&#10;` +
        `The AI branch runs at frame rate, so resolution decides how much of each 16.7 ms period ` +
        `it occupies. Depth Anything V3 exports a genuinely dynamic-shape graph, so ONE engine ` +
        `covers every size here: changing it is a restart, not a rebuild.&#10;` +
        `Sizes are multiples of 14 (ViT patch size). Watch the GPU readout beside the status to ` +
        `see the duty cycle move.&#10;&#10;` +
        `Engine benchmark, share of the 16.7 ms budget for ONE INFERENCE (BASE / SMALL):&#10;` +
        `  discrete GPU   294²  15% / 13%   714²  36% / 18%   1400² 209% / 98%&#10;` +
        `  Thor iGPU      294²  32% / 20%   714² 116% / 66%   1400² 637% / 353%&#10;&#10;` +
        `Those are the ENGINE alone. The AI row measures the whole branch — its own demosaic, ` +
        `format conversion and resize as well — which on an integrated GPU costs about as much ` +
        `again. Measured in-pipeline on the Thor iGPU with SMALL: 294² = 9 ms, 504² = 15 ms, ` +
        `714² tips over and the pipeline queues. So treat the table as a floor, not a forecast, ` +
        `and read the AI row for the truth.">` +
          AI_SIZES.map(([v, l]) =>
            `<option value="${v}"${d.ai_size === v ? " selected" : ""}>Input Res: ${l}</option>`).join("") +
        `</select>`) +
      `</div></details>` +

      // ================= right column: determinism knobs =================
      `<details class="ctlsec knobs"${sec.knobs ? " open" : ""} ` +
      `ontoggle="setSection(${hostId},'knobs',this.open)">` +
      `<summary>Knobs</summary><div class="ctlrows">` +
      row("Process",
        tog("distributed", "Distributed", d.distributed, "knob-on",
          distOk ? {tip:
            "Runs the standard critical-path application as two Holoscan processes connected " +
            "with UCXX. Off runs the same application in one process. The Application selector " +
            "chooses what runs; this knob chooses its topology."}
          : {disabled: true, tip:
            "The distributed build is not available on this device. Re-run device setup to " +
            "build and smoke-test both standard topologies."}),
        tog("mps", "MPS", d.mps, "knob-on", {disabled: true, tip:
          "DISABLED: on this bench the MPS daemon reliably WEDGES DOCKER. Twice now, after a run " +
          "left it up, every subsequent container hung in Created forever — docker start and even " +
          "docker rm -f hanging — while dockerd reported active and nvidia-smi answered normally. " +
          "Only SIGKILL on the daemon cleared it.&#10;" +
          "The plumbing is complete and verified (two containerised clients do attach to one MPS " +
          "server), so this is a one-line re-enable once the wedge is understood. Until then it is " +
          "not worth risking the bench.&#10;" +
          "CUDA Multi-Process Service lets kernels from DIFFERENT processes " +
          "run concurrently on the GPU instead of being time-sliced between contexts.&#10;" +
          "Why it pairs with Process: splitting into two processes gives each its own CUDA " +
          "context, and without MPS the GPU context-switches between them rather than running " +
          "them side by side. MPS is what turns that separation into genuine concurrency.&#10;" +
          "Composes with Green Context, which partitions SMs; MPS governs whether the " +
          "partitions can be occupied at the same time.&#10;" +
          "Host-level, like the desktop graphics service: the daemon must be running BEFORE an app " +
          "creates its CUDA context, so this applies on Restart rather than instantly."})) +

      runtimeControlsHtml(hostId, d, cap) +

      row("GPU",
        tog("igpu", "Desktop GPU Isolation", d.igpu, "knob-on", cap.igpu ? {disabled: true, tip:
          "Not implemented. Multiple GPUs are present in the detected inventory, but inventory " +
          "alone does not prove that GDM, X/Wayland, a remote desktop, or Holoviz is routed away " +
          "from benchmark compute. Explicit routing and capture-time evidence are required before " +
          "claiming desktop GPU isolation."}
          : {disabled: true, tip:
          "Not implemented. The detected inventory does not currently provide a second GPU " +
          "candidate. Even when multiple GPUs are detected, inventory alone does not prove desktop " +
          "routing or isolation from benchmark compute."}),
        tog("greenctx", "CUDA Green Context", d.greenctx, "knob-on",
          cap.greenctx ? {tip:
          "Partitions the GPU's SMs so the AI branch physically cannot occupy the critical " +
          "branch's share.&#10;" +
          "The trade: the critical kernel is capped at its partition even when the GPU is idle — " +
          "you give up peak speed for a guaranteed floor.&#10;" +
          "MEASURED (2000 samples/point, 16k–192k bodies): 47 SMs is FREE across the whole range " +
          "— within 5% of unpartitioned at every body count. 16 SMs is a hard ceiling that costs " +
          "2x even at 16k bodies and ~6x from 64k up, and it halves the workload the pipeline can " +
          "carry: over budget from 64k instead of 128k.&#10;" +
          "There is no body count at which 16 SMs becomes acceptable — it is not a cliff you fall " +
          "off when the kernel gets heavy, it is a ceiling that is always there.&#10;" +
          "One real trade, at 16k only: 16 SMs is 2x slower at p50 but tighter in the tail " +
          "(p99 2.55 vs 3.05) — the knob converting variance into latency, exactly as advertised. " +
          "By 32k its p99 is worse too.&#10;" +
          "ROI Mean does not care at all: flat at ~0.5 ms across the whole SM range."}
          : {disabled: true, tip: "SM partitioning is unavailable on this GPU."}),
        // The SM slider only appears when the knob is on, mirroring the N-Body bodies dial.
        // Runtime activation is authoritative: a rejected split becomes a visible failed run and
        // leaves the exact command and device output in Logs.
        (d.greenctx && cap.greenctx && geomOf(hostId)
          ? (() => {
              const geom = geomOf(hostId);
              const cur = clampExactSms(hostId, d.critical_sms);
              const slider = clampSms(hostId, cur);
              return `<span class="slider tip" data-tip="` +
                `How many SMs the CRITICAL branch gets; the AI branch gets the rest.&#10;` +
                `Use the slider for the platform's convenient exploration grid, or type an ` +
                `exact whole-SM request.&#10;` +
                `The device runtime decides whether the requested split can activate. If it ` +
                `cannot, the run is marked failed; open Logs for the device error.">` +
                `Critical SMs: <b id="sms-lbl-${hostId}">${cur}</b>` +
                `<input class="sms-exact" id="sms-input-${hostId}" type="number" ` +
                `min="1" max="${geom.total - 1}" step="1" value="${cur}" ` +
                `aria-label="Exact critical SM count" ` +
                `oninput="boundExactSms(${hostId}, this)" ` +
                `onkeydown="if (event.key === 'Enter') applyExactSms(${hostId})">` +
                `<button class="sms-set" type="button" ` +
                `onclick="applyExactSms(${hostId})">Set</button>` +
                `<input id="sms-slider-${hostId}" type="range" ` +
                `min="${geom.min}" max="${geom.total - geom.step}" ` +
                `step="${geom.step}" value="${slider}" ` +
                `oninput="setSms(${hostId}, this.value, false)" ` +
                `onchange="setSms(${hostId}, this.value, true)">` +
                `Rest: <b id="sms-rest-${hostId}">${geom.total - cur}</b></span>`;
            })()
          : "")) +
      `</div></details>`;
    }
  }

  // The reference flow is a precise diagram of the built-in critical-path app. It is not a generic
  // Holoscan graph, so remove it entirely while viewing an arbitrary host-span artifact. Unhiding
  // and redrawing on the selection event makes restoration immediate instead of waiting for SSE.
  const flow = document.getElementById(`flow-${hostId}`);
  if (flow) {
    const wasHidden = flow.hidden === true;
    flow.hidden = observeOnly;
    if (observeOnly) {
      flow.innerHTML = "";
      p.lastFlowKey = null;
      for (const metric of MEASURES) {
        const title = document.getElementById(`rowtitle-${metric.key}-${hostId}`);
        if (title && title.dataset) delete title.dataset.tip;
      }
      const driftPill = document.getElementById(`driftpill-${hostId}`);
      const driftNote = document.getElementById(`driftnote-${hostId}`);
      if (driftPill) driftPill.innerHTML = "";
      if (driftNote) driftNote.textContent = "";
    } else if (wasHidden) {
      p.lastFlowKey = null;
      drawFlow(hostId, h, d);
    }
  }
  const logSection = document.getElementById(`logsec-${hostId}`);
  if (logSection) {
    logSection.hidden = observeOnly;
    if (observeOnly) logSection.open = false;
  }

  // Live GPU readout sits beside the status pill: both describe the machine right now, as
  // opposed to the staged pipeline config below.
  // Key on EVERY GPU that gets rendered, not just the measurement one. gpu_load is the measured
  // device alone, so with the old key the T7000's iGPU chip only ever repainted when the dGPU's
  // numbers happened to move -- it showed stale values the rest of the time.
  const gl = h.gpu_load || {};
  // The clock chip is rendered here too, so its state has to be part of the repaint key -- or a
  // machine that loses its lock would keep showing "LOCKED" until its utilisation happened to
  // move, which is exactly the wrong failure mode for a warning.
  const ck = h.clocks || {};
  // The bridge-buffering warning renders here too. Keyed on whether it WOULD show rather than on
  // the raw p50, so it repaints the moment the state crosses the threshold without repainting on
  // every sub-millisecond wobble underneath it.
  const clk = h.clock || {};
  const glKey = ((h.gpus && h.gpus.length)
    ? h.gpus.map(g => `${g.index}:${g.util}:${g.power}`).join("|")
    : `${gl.util}|${gl.power}`) + `|${ck.locked}:${ck.sm_mhz}:${ck.mem_mhz}`
    + `|${clk.ready}:${clk.ppm}:${clk.ready ? "" : Math.round(clk.span_s || 0)}`;
  if (p.lastGlKey !== glKey) {
    p.lastGlKey = glKey;
    document.getElementById(`gpuload-${hostId}`).innerHTML =
      gpuLoadHtml(Object.assign({__hostId: hostId}, h));
  }

  // Device family, in its own slot left of Status. Keyed on the family itself rather than folded
  // into glKey: that key is GPU utilisation and clock state, which change every few seconds,
  // while this changes only when someone re-families the machine in Settings. Sharing a key
  // would repaint it constantly; giving it none would never repaint it at all.
  const prof = profileOf(hostId) || {};

  // Not brought up yet: show the message, hide everything that would act on a device with no
  // build on it. setup_complete flips by itself the moment real records arrive, so this pane
  // fills in without anyone coming back to Settings to say "done".
  const readiness = readinessView(prof);
  const ready = readiness.operational;
  const body = document.getElementById(`panebody-${hostId}`);
  const notice = document.getElementById(`notsetup-${hostId}`);
  if (body && body.hidden === ready) { body.hidden = !ready; notice.hidden = ready; }
  const setupDetail = document.getElementById(`notsetup-detail-${hostId}`);
  const setupMessage = readiness.detail || "Device readiness postconditions passed.";
  if (setupDetail && setupDetail.textContent !== setupMessage) {
    setupDetail.textContent = setupMessage;
  }

  const famKey = `${prof.device_family}|${prof.known_family}`;
  if (p.lastFamKey !== famKey) {
    p.lastFamKey = famKey;
    document.getElementById(`devfam-${hostId}`).innerHTML = deviceFamilyChip(hostId);
  }

  refreshBench(hostId);

  // Start/Restart + Stop live up next to the status, not down in the config block — the rows
  // were getting crowded and the run controls are a different kind of action.
  const actKey = `${ds}|${dirty}|${d.application_id}|${observeOnly}`;
  if (p.lastActKey !== actKey) {
    p.lastActKey = actKey;
    document.getElementById(`actions-${hostId}`).innerHTML = observeOnly
      ? `<button class="btn start runbtn" disabled>Run</button>` +
        `<button class="btn stop runbtn" disabled>Stop</button>` +
        `<span class="observeonly" role="status">${ARTIFACT_OBSERVER_EXPLANATION}</span>`
      : `<button class="${primaryCls} runbtn" onclick="apply(${hostId})" ` +
        `${primaryEnabled && ds !== "unreachable" ? "" : "disabled"}>${primaryLabel}</button>` +
        `<button class="btn stop runbtn" onclick="stop(${hostId})" ` +
        `${ds === "offline" || ds === "unreachable" ? "disabled" : ""}>Stop</button>`;
  }

  // The pending-changes warning, on its own reserved line. Repainted on its own key so it can
  // flash when it ARRIVES without the buttons above being rebuilt underneath the pointer.
  const pend = document.getElementById(`pending-${hostId}`);
  const wantPend = !!(!observeOnly && running && dirty);
  if (pend && (pend.dataset.on === "1") !== wantPend) {
    pend.dataset.on = wantPend ? "1" : "0";
    pend.innerHTML = wantPend
      ? `<span class="pendmsg">pending changes — click Run again to run with changes applied` +
        `</span>` : ``;
  }
}

// ============================== benchmark ==============================
//
// The live charts answer "what is this machine doing right now". This answers the other question:
// "what does this configuration measure, reproducibly, so it can go in a table next to another
// one". Register the config you have staged in the controls above, register some more, then run
// the lot — the driver launches each point, waits out the settle window and takes a fixed number
// of samples, so every row is comparable with every other.

// Per-host registration form state, kept out of the DOM so a stream tick cannot wipe what is
// half-typed in it.
const benchForm = {};

function bform(hostId) {
  return benchForm[hostId] || (benchForm[hostId] = {label: "", repeats: 1, samples: 0});
}

function setBench(hostId, field, value) {
  const f = bform(hostId);
  f[field] = field === "label" ? value : Math.max(0, parseInt(value, 10) || 0);
  // Deliberately no re-render: these are text inputs and rebuilding the row would take the
  // caret with it.
}

function benchPost(hostId, body) {
  return apiJson("/benchmark", Object.assign({host_id: hostId}, body));
}
