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
function sameRuntimePart(a, b) { return JSON.stringify(a) === JSON.stringify(b); }

function operatorPresetConfig() {
  const base = defaultScheduling();
  return {
    dispatcher: {policy: "fifo", priority: 99, cpu: CORES.dispatcher},
    roles: {
      critical: {pool: "dedicated", policy: "fifo", priority: 80,
                 cpu_set: [CORES.critical]},
      ai: cloneConfig(base.roles.ai),
    },
    branch_flow: cloneConfig(base.branch_flow),
  };
}

function operatorPresetActive(cfg) {
  const preset = operatorPresetConfig();
  return cfg.scheduler.type === "event_based" &&
    sameRuntimePart(cfg.dispatcher, preset.dispatcher) &&
    sameRuntimePart(cfg.roles, preset.roles) &&
    sameRuntimePart(cfg.branch_flow, preset.branch_flow);
}

function operatorSummary(cfg) {
  if (operatorPresetActive(cfg)) return "Critical dedicated FIFO/80 on CPU 7 · AI shared normal";
  const role = name => {
    const r = cfg.roles[name];
    const cpu = r.pool === "dedicated" && (r.cpu_set || []).length
      ? `@${(r.cpu_set || []).join(",")}` : "";
    return `${name === "critical" ? "Critical" : "AI"} ${r.pool}/${r.policy}${cpu}`;
  };
  return `${role("critical")} · ${role("ai")}`;
}

function schedulerSummary(cfg) {
  const scheduler = cfg.scheduler;
  if (scheduler.type === "greedy")
    return `Greedy · ${scheduler.greedy.check_recession_period_ms} ms check period`;
  const ebs = scheduler.event_based;
  const dispatcher = cfg.dispatcher;
  const dispatch = dispatcher.policy === "other" ? "normal dispatcher" :
    `${dispatcher.policy.toUpperCase()}/${dispatcher.priority} dispatcher`;
  return `EBS · ${ebs.worker_threads} workers · ${dispatch}`;
}

function runtimeRowLabel(label, tip = "") {
  return `<span class="rowlabel${tip ? " tip" : ""}"${tip ? ` data-tip="${tip}"` : ""}>` +
    `${label}</span>`;
}

function runtimeGearRow(hostId, group, label, summary, button = "", labelTip = "") {
  return `<div class="cfgrow">${runtimeRowLabel(label, labelTip)}` +
    `<div class="rowcontrols">${button}` +
    `<button class="pagebtn gearbtn tip" type="button" ` +
    `onclick="openRuntimeAdvanced(${hostId},'${group}')" ` +
    `aria-label="Advanced ${label} settings" ` +
    `data-tip="Open advanced ${label.toLowerCase()} settings. Changes are staged only after Apply.">⚙</button>` +
    `<span class="summary-text" title="${esc(summary)}">${esc(summary)}</span></div></div>`;
}

let runtimeDraft = null;

function runtimeOption(value, label, selected, disabled = false) {
  return `<option value="${value}"${selected === value ? " selected" : ""}` +
    `${disabled ? " disabled" : ""}>${label}</option>`;
}

function runtimeBool(value, call) {
  return `<select class="sel runtime-bool" onchange="${call}">` +
    runtimeOption("1", "On", value ? "1" : "0") +
    runtimeOption("0", "Off", value ? "1" : "0") + `</select>`;
}

function runtimePolicyOptions(selected, cap, deadline = false) {
  return runtimeOption("other", "Normal (SCHED_OTHER)", selected) +
    runtimeOption("fifo", "SCHED_FIFO", selected, !cap.rt) +
    runtimeOption("rr", "SCHED_RR", selected, !cap.rt) +
    (deadline ? runtimeOption("deadline", "SCHED_DEADLINE", selected, !cap.rt) : "");
}

function advancedRow(label, content, tip = "") {
  return `<div class="advanced-row"><span${tip ? ` class="tip" data-tip="${tip}"` : ""}>` +
    `${label}</span><div class="advanced-controls">${content}</div></div>`;
}

function runtimeOperatorsDrawerHtml(draft) {
  const cfg = draft.scheduling, cap = draft.cap;
  const greedy = cfg.scheduler.type === "greedy";
  const roleHtml = (name, label) => {
    const role = cfg.roles[name], deadline = role.deadline || {};
    const pinned = draft.rolePin[name];
    const tip = name === "critical"
      ? "Source/receiver, Frame Prep, critical workload, and recorder. Viewers are excluded."
      : "AI preprocessing, inference, and AI timing. Viewers are excluded.";
    const disabled = greedy ? " disabled" : "";
    const pinDisabled = greedy || role.pool !== "dedicated";
    return `<h3 class="tip" data-tip="${tip}">${label} path operators group</h3>` +
      advancedRow("Worker pool", `<select id="rt-${name}-pool" class="sel"${disabled} ` +
        `onchange="runtimeOperatorSet('${name}','pool',this.value)">` +
        runtimeOption("shared", "Shared", role.pool) +
        runtimeOption("dedicated", "Dedicated", role.pool) + `</select>`,
        "Shared means no dedicated worker threads. Dedicated gives this group its own workers; CPU pinning is separate.") +
      advancedRow("Policy", `<select id="rt-${name}-policy" class="sel"${disabled} ` +
        `onchange="runtimeOperatorSet('${name}','policy',this.value)">` +
        runtimePolicyOptions(role.policy, cap, true) + `</select>`,
        "Normal (SCHED_OTHER) has no real-time priority. FIFO and RR use priority; Deadline uses a timing budget.") +
      ((role.policy === "fifo" || role.policy === "rr")
        ? advancedRow("Priority", `<input id="rt-${name}-priority" class="runtime-num" ` +
          `type="number" min="1" max="98" value="${role.priority ?? ""}" ` +
          `onchange="runtimeOperatorSet('${name}','priority',this.value)">`,
          "Keep operator priority below the EBS dispatcher priority.") : "") +
      advancedRow("CPU pinning", `<button class="btn sm toggle${pinned ? " knob-on" : ""}" ` +
        `type="button"${pinDisabled ? " disabled" : ""} ` +
        `aria-pressed="${pinned}" onclick="runtimeOperatorSet('${name}','cpu_pin',${!pinned})">` +
        `Pin to CPU</button>` +
        (pinned && !pinDisabled ? ` <input id="rt-${name}-cpus" class="runtime-cpus" type="text" ` +
          `placeholder="Required, e.g. 4 or 4-7" value="${esc(draft.cpuText[name])}" ` +
          `onchange="runtimeOperatorSet('${name}','cpu_set',this.value)">` : ""),
        "Off means unpinned. On pins dedicated workers to the shown CPUs; examples: 4 or 4-7.") +
      (role.policy === "deadline" ? advancedRow("Runtime / deadline / period",
        `<input id="rt-${name}-runtime" class="runtime-num wide" type="number" min="1" ` +
        `value="${deadline.runtime_us ?? ""}" onchange="runtimeOperatorSet('${name}','runtime_us',this.value)"> / ` +
        `<input id="rt-${name}-deadline" class="runtime-num wide" type="number" min="1" ` +
        `value="${deadline.deadline_us ?? ""}" onchange="runtimeOperatorSet('${name}','deadline_us',this.value)"> / ` +
        `<input id="rt-${name}-period" class="runtime-num wide" type="number" min="1" ` +
        `value="${deadline.period_us ?? ""}" onchange="runtimeOperatorSet('${name}','period_us',this.value)"> µs`,
        "Requires a Dedicated pool and a non-empty CPU set; runtime ≤ deadline ≤ period.") : "");
  };
  const flowHtml = (name, label) => {
    const flow = cfg.branch_flow[name];
    return advancedRow(label, `<select class="sel" ` +
      `onchange="runtimeOperatorSet('flow-${name}','mode',this.value)">` +
      runtimeOption("backpressure", "Backpressure", flow.mode) +
      runtimeOption("drop_new", "Drop New", flow.mode) +
      runtimeOption("keep_latest", "Keep Latest", flow.mode) + `</select>` +
      `<input id="rt-flow-${name}-capacity" class="runtime-num" type="number" min="1" max="64" ` +
      `${flow.mode === "keep_latest" ? "disabled" : ""} value="${flow.capacity}" ` +
      `aria-label="${label} fan-out receiver capacity" ` +
      `onchange="runtimeOperatorSet('flow-${name}','capacity',this.value)">`,
      "Backpressure waits, Drop New rejects incoming work, Keep Latest replaces queued work. Capacity is 1–64.");
  };
  const rtUnavailable = cap.rt ? "" :
    `<div class="runtime-note">Real-time policies are disabled because this device has no verified PREEMPT_RT kernel.</div>`;
  return `<div class="advanced-section">${roleHtml("critical", "Critical")}` +
    `${roleHtml("ai", "AI")}${rtUnavailable}</div>` +
    `<div class="advanced-section"><h3 class="tip" ` +
    `data-tip="Queue behavior on the two ports that receive fan-out frames before each downstream path begins.">` +
    `Fan-out receiver ports</h3>${flowHtml("critical", "Critical path")}` +
    `${flowHtml("ai", "AI path")}</div>`;
}

function runtimeSchedulerDrawerHtml(draft) {
  const cfg = draft.scheduling, scheduler = cfg.scheduler, cap = draft.cap;
  const dispatcher = cfg.dispatcher;
  const greedy = scheduler.type === "greedy";
  const ebs = scheduler.event_based || {};
  return `<div class="advanced-section"><h3 class="tip" ` +
    `data-tip="GreedyScheduler checks work on one thread; EventBasedScheduler dispatches ready work across workers.">Holoscan scheduler</h3>` +
    advancedRow("Scheduler", `<select class="sel" onchange="runtimeSchedulerSet('scheduler','type',this.value)">` +
      runtimeOption("event_based", "EventBasedScheduler", scheduler.type) +
      runtimeOption("greedy", "GreedyScheduler", scheduler.type) + `</select>`,
      "GreedyScheduler checks work on one thread; EventBasedScheduler dispatches ready work across workers.") +
    (greedy ? advancedRow("Recheck period", `<input id="rt-greedy-period" class="runtime-num wide" ` +
      `type="number" min="0" max="60000" step="0.1" ` +
      `value="${scheduler.greedy.check_recession_period_ms}" ` +
      `onchange="runtimeSchedulerSet('greedy','period',this.value)"> ms`,
      "How long GreedyScheduler waits before checking an unavailable operator again.") :
      advancedRow("Workers", `<input id="rt-workers" class="runtime-num" type="number" min="1" ` +
        `max="256" value="${ebs.worker_threads}" ` +
        `onchange="runtimeSchedulerSet('ebs','workers',this.value)">`,
        "Number of EventBasedScheduler worker threads.") +
      advancedRow("Queue stealing", runtimeBool(ebs.queue_stealing,
        `runtimeSchedulerSet('ebs','queue_stealing',this.value)`),
        "Lets idle workers take ready work from other worker queues.") +
      advancedRow("Post-check fast path", runtimeBool(ebs.worker_postcheck_fastpath,
        `runtimeSchedulerSet('ebs','worker_postcheck_fastpath',this.value)`),
        "Lets a worker immediately continue when its post-run check finds more ready work.") +
      advancedRow("Performance log", runtimeBool(ebs.log_perf_stats,
        `runtimeSchedulerSet('ebs','log_perf_stats',this.value)`),
        "Writes scheduler performance statistics to the runtime log.")) +
    `</div><div class="advanced-section"><h3 class="tip" ` +
    `data-tip="The EventBasedScheduler control thread that dispatches ready operators to workers.">` +
    `EBS dispatcher</h3>` +
    (greedy ? `<div class="runtime-note">Unavailable with GreedyScheduler.</div>` :
      advancedRow("Policy", `<select id="rt-dispatcher-policy" class="sel" ` +
        `onchange="runtimeSchedulerSet('dispatcher','policy',this.value)">` +
        runtimePolicyOptions(dispatcher.policy, cap) + `</select>`,
        "Normal has no real-time priority; FIFO and RR use priority. Deadline is not suitable here.") +
      ((dispatcher.policy === "fifo" || dispatcher.policy === "rr")
        ? advancedRow("Priority", `<input id="rt-dispatcher-priority" class="runtime-num" ` +
          `type="number" min="2" max="99" value="${dispatcher.priority ?? ""}" ` +
          `onchange="runtimeSchedulerSet('dispatcher','priority',this.value)">`,
          "Real-time dispatcher priority; it must be higher than operator priorities.") : "") +
      advancedRow("CPU pinning", `<button class="btn sm toggle${draft.dispatcherPin ? " knob-on" : ""}" ` +
        `type="button" aria-pressed="${draft.dispatcherPin}" ` +
        `onclick="runtimeSchedulerSet('dispatcher','cpu_pin',${!draft.dispatcherPin})">Pin to CPU</button>` +
        (draft.dispatcherPin ? ` <input id="rt-dispatcher-cpu" class="runtime-num" type="number" ` +
          `min="0" max="65535" placeholder="Required" value="${dispatcher.cpu ?? ""}" ` +
          `onchange="runtimeSchedulerSet('dispatcher','cpu',this.value)">` : ""),
        "Off means unpinned. On pins the EBS dispatcher to the shown CPU.")) + `</div>`;
}

function renderRuntimeDrawer() {
  if (!runtimeDraft) return;
  const names = {operators: "Operators", scheduler: "Scheduler"};
  document.getElementById("runtime-title").textContent = `Advanced ${names[runtimeDraft.group]}`;
  document.getElementById("runtime-body").innerHTML = runtimeDraft.group === "operators"
    ? runtimeOperatorsDrawerHtml(runtimeDraft) : runtimeSchedulerDrawerHtml(runtimeDraft);
  const error = document.getElementById("runtime-error");
  error.hidden = true; error.textContent = ""; error.className = "advanced-error";
}

function openRuntimeAdvanced(hostId, group) {
  if (benchRunning()) {
    toast("Device temporarily unavailable", "Registered experiments are running.");
    return;
  }
  const desired = ui[hostId] && ui[hostId].desired;
  if (!desired || !["operators", "scheduler"].includes(group)) return;
  const scheduling = cloneConfig(desired.scheduling || defaultScheduling());
  runtimeDraft = {hostId, group, scheduling, cap: caps(hostId), geom: geomOf(hostId),
    cpuText: {critical: (scheduling.roles.critical.cpu_set || []).join(","),
              ai: (scheduling.roles.ai.cpu_set || []).join(",")},
    rolePin: {critical: (scheduling.roles.critical.cpu_set || []).length > 0,
              ai: (scheduling.roles.ai.cpu_set || []).length > 0},
    dispatcherPin: scheduling.dispatcher.cpu !== null};
  document.getElementById("runtime-drawer").hidden = false;
  document.getElementById("runtime-scrim").hidden = false;
  renderRuntimeDrawer();
}

function closeRuntimeAdvanced() {
  runtimeDraft = null;
  document.getElementById("runtime-drawer").hidden = true;
  document.getElementById("runtime-scrim").hidden = true;
}

function runtimeOperatorSet(target, key, value) {
  if (!runtimeDraft || runtimeDraft.group !== "operators") return;
  const cfg = runtimeDraft.scheduling;
  if (target.startsWith("flow-")) {
    const flow = cfg.branch_flow[target.slice(5)];
    if (key === "mode") { flow.mode = value; if (value === "keep_latest") flow.capacity = 1; }
    else flow.capacity = +value;
  } else {
    const role = cfg.roles[target];
    if (key === "pool") {
      role.pool = value;
      if (value === "shared") {
        role.policy = "other"; role.cpu_set = []; runtimeDraft.cpuText[target] = "";
        runtimeDraft.rolePin[target] = false;
        delete role.priority; delete role.deadline;
      }
    } else if (key === "policy") {
      role.policy = value;
      if (value !== "other") role.pool = "dedicated";
      if (value === "fifo" || value === "rr") {
        role.priority = Number.isInteger(role.priority) ? role.priority : 80; delete role.deadline;
        cfg.dispatcher = {policy: "fifo", priority: 99, cpu: cfg.dispatcher.cpu};
        runtimeDraft.dispatcherPin = cfg.dispatcher.cpu !== null;
      } else if (value === "deadline") {
        delete role.priority;
        role.deadline = role.deadline || {runtime_us: 1000, deadline_us: 10000, period_us: 10000};
      } else { delete role.priority; delete role.deadline; }
    } else if (key === "cpu_pin") {
      runtimeDraft.rolePin[target] = value === true || value === "1";
      if (runtimeDraft.rolePin[target]) {
        runtimeDraft.cpuText[target] ||= String(target === "critical" ? CORES.critical : CORES.load);
      } else { runtimeDraft.cpuText[target] = ""; role.cpu_set = []; }
    } else if (key === "cpu_set") runtimeDraft.cpuText[target] = value;
    else if (["runtime_us", "deadline_us", "period_us"].includes(key))
      (role.deadline || (role.deadline = {}))[key] = +value;
    else role[key] = +value;
  }
  renderRuntimeDrawer();
}

function runtimeSchedulerSet(target, key, value) {
  if (!runtimeDraft || runtimeDraft.group !== "scheduler") return;
  const cfg = runtimeDraft.scheduling;
  if (target === "scheduler") {
    const base = defaultScheduling();
    cfg.scheduler = value === "greedy"
      ? {type: "greedy", greedy: {check_recession_period_ms: 0}}
      : cloneConfig(base.scheduler);
    cfg.dispatcher = cloneConfig(base.dispatcher);
    if (value === "greedy" || Object.values(cfg.roles).some(role => role.policy !== "other")) {
      cfg.roles = cloneConfig(base.roles);
      runtimeDraft.cpuText = {critical: "", ai: ""};
      runtimeDraft.rolePin = {critical: false, ai: false};
    }
  } else if (target === "greedy") cfg.scheduler.greedy.check_recession_period_ms = +value;
  else if (target === "ebs") {
    cfg.scheduler.event_based[key === "workers" ? "worker_threads" : key] =
      key === "workers" ? +value : value === true || value === "1";
  } else if (target === "dispatcher") {
    const item = cfg.dispatcher;
    if (key === "policy") {
      item.policy = value;
      if (value === "other") delete item.priority;
      else if (!Number.isInteger(item.priority)) item.priority = 99;
    } else if (key === "cpu_pin") {
      runtimeDraft.dispatcherPin = value === true || value === "1";
      item.cpu = runtimeDraft.dispatcherPin ? (item.cpu ?? CORES.dispatcher) : null;
    } else if (key === "cpu") {
      item.cpu = value === "" ? null : +value;
      runtimeDraft.dispatcherPin = true;
    }
    else item[key] = +value;
  }
  renderRuntimeDrawer();
}

function runtimeFieldError(field, message) { return {field, message}; }
function validateRuntimeDraft() {
  const draft = runtimeDraft;
  if (!draft) return runtimeFieldError("", "No advanced settings are open.");
  const cfg = draft.scheduling;
  if (draft.group === "scheduler") {
    const scheduler = cfg.scheduler;
    if (scheduler.type === "greedy") {
      const n = +scheduler.greedy.check_recession_period_ms;
      if (!Number.isFinite(n) || n < 0 || n > 60000)
        return runtimeFieldError("greedy-period", "Recheck period must be between 0 and 60000 ms.");
    } else {
      const n = +scheduler.event_based.worker_threads;
      if (!Number.isInteger(n) || n < 1 || n > 256)
        return runtimeFieldError("workers", "Workers must be a whole number from 1 to 256.");
    }
  }
  const dispatcher = cfg.dispatcher;
  if (!draft.cap.rt && (["fifo", "rr"].includes(dispatcher.policy) ||
      Object.values(cfg.roles).some(role => role.policy !== "other")))
    return runtimeFieldError("dispatcher-policy", "Real-time policies are unavailable on this device.");
  if (draft.dispatcherPin && dispatcher.cpu === null)
    return runtimeFieldError("dispatcher-cpu", "Enter a CPU number, or turn CPU pinning off.");
  if (dispatcher.cpu !== null && (!Number.isInteger(dispatcher.cpu) || dispatcher.cpu < 0 || dispatcher.cpu > 65535))
    return runtimeFieldError("dispatcher-cpu", "Dispatcher CPU must be a whole number from 0 to 65535.");
  if (["fifo", "rr"].includes(dispatcher.policy) &&
      (!Number.isInteger(dispatcher.priority) || dispatcher.priority < 2 || dispatcher.priority > 99))
    return runtimeFieldError("dispatcher-priority", "Dispatcher priority must be from 2 to 99.");
  const used = new Map();
  if (dispatcher.cpu !== null) used.set(dispatcher.cpu, "dispatcher");
  let highestRole = 0;
  for (const name of ["critical", "ai"]) {
    const role = cfg.roles[name];
    const cpus = parseCpuSetInput(runtimeDraft.cpuText[name]);
    if (cpus === null) return runtimeFieldError(`${name}-cpus`, "Use CPU numbers or ranges, for example 4-7,10.");
    if (runtimeDraft.rolePin[name] && !cpus.length)
      return runtimeFieldError(`${name}-cpus`, "Enter one or more CPUs, or turn CPU pinning off.");
    role.cpu_set = role.pool === "dedicated" && runtimeDraft.rolePin[name] ? cpus : [];
    for (const cpu of role.cpu_set) {
      if (used.has(cpu)) return runtimeFieldError(`${name}-cpus`, `CPU ${cpu} overlaps the ${used.get(cpu)} setting.`);
      used.set(cpu, `${name} group`);
    }
    if (["fifo", "rr"].includes(role.policy)) {
      if (!Number.isInteger(role.priority) || role.priority < 1 || role.priority > 98)
        return runtimeFieldError(`${name}-priority`, `${name === "critical" ? "Critical" : "AI"} priority must be from 1 to 98.`);
      highestRole = Math.max(highestRole, role.priority);
    }
    if (role.policy === "deadline") {
      const dl = role.deadline || {}, values = [dl.runtime_us, dl.deadline_us, dl.period_us];
      if (!role.cpu_set.length) return runtimeFieldError(`${name}-cpus`, "Deadline policy requires a non-empty CPU set.");
      if (!values.every(value => Number.isInteger(value) && value > 0 && value <= 3600000000) ||
          !(values[0] <= values[1] && values[1] <= values[2]))
        return runtimeFieldError(`${name}-runtime`, "Deadline values must be whole numbers with runtime ≤ deadline ≤ period.");
    }
  }
  if (draft.group === "operators") {
    for (const name of ["critical", "ai"]) {
      const flow = cfg.branch_flow[name], n = +flow.capacity;
      if (!Number.isInteger(n) || n < 1 || n > 64)
        return runtimeFieldError(`flow-${name}-capacity`, `${name === "critical" ? "Critical" : "AI"} capacity must be 1–64.`);
    }
  }
  if (highestRole && (!["fifo", "rr"].includes(dispatcher.policy) || dispatcher.priority <= highestRole))
    return runtimeFieldError("dispatcher-priority", "The real-time dispatcher priority must be higher than every operator priority.");
  return null;
}

function showRuntimeDraftError(error) {
  const box = document.getElementById("runtime-error");
  box.hidden = false; box.textContent = error.message; box.className = "advanced-error";
  if (error.field) {
    const input = document.getElementById(`rt-${error.field}`);
    if (input) { input.classList.add("runtime-invalid"); if (input.focus) input.focus(); }
  }
}

function applyRuntimeAdvanced() {
  const error = validateRuntimeDraft();
  if (error) { showRuntimeDraftError(error); return false; }
  const draft = runtimeDraft, desired = ui[draft.hostId].desired;
  if (draft.group === "operators") {
    desired.scheduling.dispatcher = cloneConfig(draft.scheduling.dispatcher);
    desired.scheduling.roles = cloneConfig(draft.scheduling.roles);
    desired.scheduling.branch_flow = cloneConfig(draft.scheduling.branch_flow);
  } else if (draft.group === "scheduler") {
    desired.scheduling.scheduler = cloneConfig(draft.scheduling.scheduler);
    desired.scheduling.dispatcher = cloneConfig(draft.scheduling.dispatcher);
    desired.scheduling.roles = cloneConfig(draft.scheduling.roles);
  }
  const hostId = draft.hostId;
  if (panes[hostId]) panes[hostId].lastCtlKey = null;
  closeRuntimeAdvanced(); refresh(hostId);
  return true;
}

function resetRuntimeAdvanced() {
  if (!runtimeDraft) return;
  const base = defaultScheduling();
  if (runtimeDraft.group === "operators") {
    runtimeDraft.scheduling.roles = cloneConfig(base.roles);
    runtimeDraft.scheduling.branch_flow = cloneConfig(base.branch_flow);
    runtimeDraft.cpuText = {critical: "", ai: ""};
    runtimeDraft.rolePin = {critical: false, ai: false};
  } else if (runtimeDraft.group === "scheduler") {
    runtimeDraft.scheduling.scheduler = cloneConfig(base.scheduler);
    runtimeDraft.scheduling.dispatcher = cloneConfig(base.dispatcher);
    runtimeDraft.dispatcherPin = false;
    if (Object.values(runtimeDraft.scheduling.roles).some(role => role.policy !== "other")) {
      runtimeDraft.scheduling.roles = cloneConfig(base.roles);
      runtimeDraft.cpuText = {critical: "", ai: ""};
      runtimeDraft.rolePin = {critical: false, ai: false};
    }
  }
  renderRuntimeDrawer();
}

function runtimeDrawerBenchmarkLock(active) {
  if (!active || !runtimeDraft) return;
  closeRuntimeAdvanced();
  toast("Device temporarily unavailable", "Registered experiments are running.");
}

function runtimeDrawerClick(event) {
  if (event.target.id === "runtime-close" || event.target.id === "runtime-cancel" ||
      event.target.id === "runtime-scrim") closeRuntimeAdvanced();
  if (event.target.id === "runtime-reset") resetRuntimeAdvanced();
  if (event.target.id === "runtime-apply") applyRuntimeAdvanced();
}
function runtimeDrawerKeydown(event) {
  if (event.key === "Escape" && runtimeDraft) closeRuntimeAdvanced();
}
document.addEventListener("click", runtimeDrawerClick);
document.addEventListener("keydown", runtimeDrawerKeydown);

async function srcDetect(hostId) {
  const btn = document.getElementById("cfg-detect");
  if (btn) { btn.disabled = true; btn.textContent = "Detecting…"; }
  return runUiAction("Sensor detection failed", async () => {
    try {
      const res = await hostsApi({op: "probe_bridge", host_id: hostId});
      if (res && res.bridge && last[hostId]) last[hostId].bridge = res.bridge;
      const found = res && res.probe && res.probe.bridge_ip;
      const sn = res && res.probe && res.probe.sensor_number;
      const ip = document.getElementById("cfg-ip");
      const exp = document.getElementById("cfg-exp");
      if (ip && found) ip.value = found;
      if (exp && typeof sn === "number") exp.value = sn;
      if (found) srcDirty();     // the form changed; Save is what writes it
      if (panes[hostId]) panes[hostId].lastCtlKey = null;
      refresh(hostId);
    } finally {
      if (btn) { btn.disabled = false; btn.textContent = "Detect"; }
    }
  });
}



function setSource(hostId, value) {
  return runUiAction("Source update failed", async () => {
    const res = await hostsApi({op: "update", host_id: hostId, source: value});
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
  d.scheduling = d.scheduling || defaultScheduling();
  d.mps = false;  // unavailable controls must never leave an invisible staged request enabled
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
  // IS included because applying the GPU Isolation drawer must rebuild its compact summary.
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
      : {tip: `Enable Holoviz for ${what} view. Requires graphical desktop to be enabled. ` +
              `Graphics activity can impact compute.`};
    const row = (label, ...items) => {
      const spec = typeof label === "string" ? {text: label, tip: ""} : label;
      return `<div class="cfgrow">${runtimeRowLabel(spec.text, spec.tip)}${items.join("")}</div>`;
    };
    const applicationChoices = APPLICATIONS.filter(app =>
      app.id !== "critical-path-distributed" &&
      (app.runner_adapter !== "host-span-artifact" ||
       (h.runner_adapter === "host-span-artifact" && h.application_id === app.id)));
    const applicationRow = applicationChoices.length > 1 ? row("Application",
      `<select class="sel tip" onchange="setApplication(${hostId}, this.value)" ` +
      `data-tip="Selects the Holoscan application. The Topology control selects the topology ` +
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
      // ================= left column: input and workload =================
      `<details class="ctlsec"${sec.cfg ? " open" : ""} ` +
      `ontoggle="setSection(${hostId},'cfg',this.open)">` +
      `<summary>Input &amp; Workload</summary><div class="ctlrows">` +
      applicationRow +
      row("Viewers",
        tog("cam", "Camera", d.cam, "cam-on", vizTip("camera")),
        tog("depth", "Depth Map", d.depth, "depth-on",
            vizTip("depth map"))) +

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
          ? `<span class="slider tip" data-tip="Adjust the number of bodies using the slider.">` +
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
        `<select class="sel tip" onchange="setAiModel(${hostId}, this.value)" data-tip="${
          !d.load ? "Disable the AI workload."
          : d.ai_model === "DA3-SMALL"
          ? "Depth Anything V3 with SMALL backbone (80M parameters)."
          : "Depth Anything V3 with BASE backbone (120M parameters)."}">` +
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

      // ================= right column: layered runtime settings =================
      `<details class="ctlsec knobs"${sec.knobs ? " open" : ""} ` +
      `ontoggle="setSection(${hostId},'knobs',this.open)">` +
      `<summary>Runtime Settings</summary><div class="ctlrows">` +
      row("Graphical Desktop",
        `<button class="btn toggle tip ${d.graphical_desktop !== false ? "knob-on" : ""}" ` +
        `onclick="toggle(${hostId},'graphical_desktop')" ` +
        `data-tip="Stages the desktop state for the next Run or registered experiment. ` +
        `OFF temporarily stops GDM before the application starts. Stop, failure, or benchmark ` +
        `completion always restores GDM ON. This does not change the device immediately." ` +
        `aria-label="Graphical Desktop ${d.graphical_desktop !== false ? "ON" : "OFF"}">` +
        `${d.graphical_desktop !== false ? "ON" : "OFF"}</button>` +
        `<span class="gdmstate ${gdmState}">Device now: ${gdmState}</span>`) +
      row({text: "Topology & Process", tip:
          "Controls process topology, process wake-up latency, and process-level GPU sharing."},
        `<button class="btn toggle tip ${d.distributed ? "knob-on" : ""}${distOk ? "" : " ph"}" ` +
        `type="button" ${distOk ? `onclick="setTopology(${hostId},${!d.distributed})"` : "disabled"} ` +
        `data-tip="${distOk ? "Run application fragments in different processes, communication via UCXX. See app graph for details when button is enabled." :
          "The distributed build is not available. Re-run device setup to build and smoke-test both topologies."}" ` +
        `aria-pressed="${d.distributed}">Distributed${distOk ? "" : ": N/A"}</button>` +
        `<button class="btn toggle tip ${d.scheduling.pm_qos_latency_us !== null ? "knob-on" : ""}" ` +
        `type="button" onclick="setPmQosMode(${hostId},'${d.scheduling.pm_qos_latency_us === null ? "target" : "off"}')" ` +
        `data-tip="Request minimum CPU wake-up latency (0 µs) for the application process. This does not change CPU governors." ` +
        `aria-pressed="${d.scheduling.pm_qos_latency_us !== null}">PM-QoS</button>` +
        (d.scheduling.pm_qos_latency_us !== null
          ? `<label class="slider tip" data-tip="Requested process wake-up latency in microseconds (0–1,000,000).">` +
            `<input class="runtime-num" type="number" min="0" max="1000000" step="1" ` +
            `value="${d.scheduling.pm_qos_latency_us}" aria-label="PM-QoS target in microseconds" ` +
            `onchange="setPmQos(${hostId},this.value)"> µs</label>` : "") +
        `<button class="btn toggle tip ph" type="button" disabled ` +
        `data-tip="MPS systematically turns on distributed topology. Check app graph for distributed topology.">` +
        `MPS: N/A</button>`) +
      runtimeGearRow(hostId, "operators", "Operators", operatorSummary(d.scheduling),
        `<button class="btn toggle tip ${operatorPresetActive(d.scheduling) ? "knob-on" : ""}` +
        `${cap.rt ? "" : " ph"}" type="button" ${cap.rt ? `onclick="setOperatorPreset(${hostId})"` : "disabled"} ` +
        `aria-pressed="${operatorPresetActive(d.scheduling)}" ` +
        `data-tip="Set critical-path operators to dedicated FIFO/80 workers on CPU 7 and AI operators to shared normal workers. ` +
        `Also set the separate EBS dispatcher to FIFO/99 on CPU 5 so it outranks the FIFO workers.">` +
        `SCHED_FIFO, Pin Core &amp; Worker${cap.rt ? "" : ": N/A"}</button>`,
        "Controls worker pools, CPU affinity, scheduling policy, and fan-out queues for the critical and AI paths.") +
      row({text: "Scheduler", tip:
          "GreedyScheduler checks work on one thread; EventBasedScheduler dispatches ready work across workers."},
        `<div class="rowcontrols"><select class="sel" onchange="setSchedulerPreset(${hostId},this.value)">` +
        runtimeOption("event_based", "EventBasedScheduler (default)", d.scheduling.scheduler.type) +
        runtimeOption("greedy", "GreedyScheduler (default)", d.scheduling.scheduler.type) + `</select>` +
        `<button class="pagebtn gearbtn tip" type="button" onclick="openRuntimeAdvanced(${hostId},'scheduler')" ` +
        `aria-label="Advanced Scheduler settings" ` +
        `data-tip="Open advanced scheduler settings. Changes are staged only after Apply.">⚙</button>` +
        `<span class="summary-text" title="${esc(schedulerSummary(d.scheduling))}">` +
        `${esc(schedulerSummary(d.scheduling))}</span></div>`) +
      row("GPU Isolation",
        tog("igpu", "Graphics on iGPU", d.igpu, "knob-on", {disabled: true, tip:
          "Not implemented. GPU inventory does not prove that desktop rendering is routed away from benchmark compute."}),
        tog("greenctx", "Green Context", d.greenctx, "knob-on",
          cap.greenctx ? {tip:
          "Split GPU SMs between critical-path CUDA work (capture/frame prep and ROI or N-Body) " +
          "and AI-path CUDA work (preprocessing and inference). Not all combinations are accepted at runtime."}
          : {disabled: true, tip: "SM partitioning is unavailable on this GPU."}),
        (d.greenctx && cap.greenctx && geomOf(hostId) ? (() => {
          const geom = geomOf(hostId), exact = clampExactSms(hostId, d.critical_sms);
          return `<span class="slider tip" data-tip="Critical-path SM allocation; the AI path receives the remainder. ` +
            `The device validates the requested split when the next run starts.">` +
            `<input id="sms-slider-${hostId}" type="range" min="${geom.min}" ` +
            `max="${geom.total - geom.step}" step="${geom.step}" value="${clampSms(hostId, exact)}" ` +
            `oninput="setSmsInline(${hostId},this.value,false)" ` +
            `onchange="setSmsInline(${hostId},this.value,true)">` +
            `<input id="sms-input-${hostId}" class="runtime-num" type="number" min="1" ` +
            `max="${geom.total - 1}" step="1" value="${exact}" ` +
            `aria-label="Exact critical SM count" onchange="setSmsExactInline(${hostId},this.value)">` +
            `<span><b id="sms-lbl-${hostId}">${exact}</b> critical / ` +
            `<b id="sms-rest-${hostId}">${geom.total - exact}</b> rest</span></span>`;
        })() : "")) +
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
  const repairRequired = ((prof.readiness || {}).status === "repair_required");
  const setupTitle = document.getElementById(`notsetup-title-${hostId}`);
  const setupNext = document.getElementById(`notsetup-next-${hostId}`);
  const copyRepair = document.getElementById(`copy-repair-${hostId}`);
  if (setupTitle) setupTitle.textContent = repairRequired
    ? "Device repair required" : "New host device. Please set up using agents.";
  if (setupNext) setupNext.textContent = repairRequired
    ? "The application was not launched. Repair preserves existing benchmark results."
    : "This pane fills in after setup completes.";
  if (copyRepair) copyRepair.hidden = !repairRequired;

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
      : `<button class="${primaryCls} runbtn tip" onclick="apply(${hostId})" ` +
        `data-tip="Run experiment live under current setting" ` +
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
