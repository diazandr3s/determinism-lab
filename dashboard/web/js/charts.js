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
// One block per device on the Experiments page. The benchmark markup itself is unchanged and
// still addressed as `bench-<id>`; only where that element hangs has moved, so refreshBench and
// every handler inside it keep working exactly as they did.
//
// All devices are shown at once rather than following the Hosts tab selection: comparing what is
// queued on one machine with what is queued on another is the normal reason to be on this page,
// and a tab strip here would hide exactly that.
// THE EXPERIMENTS PAGE: one table, every device, one row per registered point.
//
// Rows appear the moment something is registered and fill in as the driver reaches them, so the
// same table answers "what have I queued" and "what did it measure" -- which are the same
// question a few minutes apart. Columns are the catalogued metrics; the statistic shown across them
// is one choice (p50 / p99 / std / max), because comparing p50 on one row against p99 on another
// is the mistake this page exists to prevent.
// "<device> · <label>", resolved against the registry every repaint.
//
// One table now holds points from every machine, and "nbody 32k · K1+K2" says nothing about which
// box produced it -- which is exactly the comparison the table exists to make. Doing it here rather
// than at registration means the name is always the CURRENT one, so renaming a device in Settings
// relabels its rows instead of splitting them across two names.
//
// Unconditional, with no attempt to detect a name already in the label. Labels stored by the
// build that DID bake the name in are migrated once, server-side, by Bench._strip_baked_host_names
// -- see the reasoning there. A render-time guess cannot be made correct: after a rename the old
// name is gone, so there is nothing left to match against.
/*
 * What a point is CALLED.
 *
 * A stored label wins. Otherwise it is "<device>-<n>", assembled here rather than at registration
 * so the device part follows a rename -- the server deliberately stores only the number (see
 * BenchStore.display_label, which is the same rule for the progress line and the CSV export).
 *
 * This used to prepend the device name to EVERY label, including the config-derived default, so
 * the table read "T7000 · nbody 32k · DA3-BASE @504 · no knobs" in a column sitting next to one
 * that said the same thing again. The device now has its own column and the label is a short
 * handle you can say out loud.
 */
function expLabel(hid, label, seq) {
  return label || `${hostName(hid)}-${seq || 1}`;
}

/*
 * WHICH POINTS ARE TICKED, for Start Selected.
 *
 * Browser-only and deliberately not persisted: a selection is what you are about to do, not a
 * property of the experiment. Keyed "<host>:<expId>" because experiment ids are unique across the
 * whole store but the host is needed to act on them and reading it back out of a key is worse than
 * carrying it.
 *
 * Entries for points that no longer exist are pruned on every render rather than on delete, so
 * unregistering something cannot leave a ghost in the count or send a stale id to the driver.
 */
const selectedExps = new Set();
// Row-local disclosure state for the registered Configuration column. Browser-only, like
// selection: expanding a description changes presentation, never the experiment itself.
const expandedConfigs = new Set();

/*
 * HOVER ONE ROW, LIGHT UP ITS COUNTERPARTS IN THE OTHER TABLE.
 *
 * The two tables are the same list seen twice -- what you asked for above, what came back below --
 * and the join between them is an experiment id that appears in neither. So relating a result to
 * the configuration that produced it meant reading a label in one table and hunting for it in the
 * other, which is exactly the kind of lookup a highlight removes.
 *
 * It is many-to-many in one direction: one registered point with repeats: 3 has three result rows,
 * and all three light up together, which also makes "these are repeats of one thing" visible
 * without reading the Rep column.
 *
 * ONE delegated listener on the container, not a handler per row. The tables are rebuilt from
 * innerHTML whenever anything moves, and per-row handlers would be re-attached on every repaint --
 * or, worse, silently lost on the repaint that happened between mouseover and mouseout.
 */
function linkHover() {
  const el = document.getElementById("experiments-body");
  if (!el || el._linked) return;
  el._linked = true;
  const paint = (key, on) => {
    el.querySelectorAll(`tr.explink[data-exp="${key}"]`)
      .forEach(tr => tr.classList.toggle("linkhi", on));
  };
  el.addEventListener("mouseover", (e) => {
    const tr = e.target.closest("tr.explink");
    if (tr && tr.dataset.exp) paint(tr.dataset.exp, true);
  });
  el.addEventListener("mouseout", (e) => {
    const tr = e.target.closest("tr.explink");
    if (tr && tr.dataset.exp) paint(tr.dataset.exp, false);
  });
}

function selKey(hid, expId) { return `${hid}:${expId}`; }

function toggleExpSel(hid, expId) {
  const k = selKey(hid, expId);
  if (!selectedExps.delete(k)) selectedExps.add(k);
  repaintExperiments();
}

function toggleSelectAll() {
  // Reads what is CURRENTLY on screen rather than a remembered flag, so the button always means
  // the opposite of what you can see -- including after points were added or removed underneath it.
  const all = currentExpKeys();
  const every = all.length && all.every(k => selectedExps.has(k));
  selectedExps.clear();
  if (!every) all.forEach(k => selectedExps.add(k));
  repaintExperiments();
}

function toggleRegisteredConfig(hid, expId) {
  const key = selKey(hid, expId);
  if (!expandedConfigs.delete(key)) expandedConfigs.add(key);
  repaintExperiments();
}

// Every registered point in the lab, as selection keys.
function currentExpKeys(hosts = last) {
  const out = [];
  for (const [hid, h] of Object.entries(hosts)) {
    for (const e of ((h.bench || {}).queue || [])) out.push(selKey(+hid, e.id));
  }
  return out;
}

function benchRunSelected() {
  const live = new Set(currentExpKeys());
  const ids = [...selectedExps].filter(k => live.has(k)).map(k => +k.split(":")[1]);
  if (!ids.length) return;
  apiJson("/benchmark", {action: "run_all", exp_ids: ids})
    .catch(err => alert(err.message || "could not start"));
}

function selectedPhysicalPair(hosts = last) {
  const live = new Set(currentExpKeys(hosts));
  const keys = [...selectedExps].filter(k => live.has(k));
  if (keys.length !== 2) return null;
  const parsed = keys.map(k => k.split(":").map(Number));
  if (parsed[0][0] !== parsed[1][0]) return null;
  return {hostId: parsed[0][0], experimentIds: parsed.map(item => item[1])};
}

async function benchValidatePhysicalSource() {
  const pair = selectedPhysicalPair();
  if (!pair) return;
  try {
    const preview = await apiJson("/benchmark", {
      action: "validate_source", host_id: pair.hostId,
      exp_ids: pair.experimentIds, apply: false,
    });
    const source = ((preview.evidence || {}).source || "physical").toUpperCase();
    const caveat = (preview.evidence || {}).metric_caveat || "Metric qualifications are unchanged.";
    if (!confirm(`Validation preview passed for ${source}.\n\n${caveat}\n\n` +
                 `Promote this selected source path into current readiness?`)) return;
    await apiJson("/benchmark", {
      action: "validate_source", host_id: pair.hostId,
      exp_ids: pair.experimentIds, apply: true,
    });
  } catch (err) {
    alert(err.message || "physical source validation failed");
  }
}

// Force the next renderExperiments() to redraw. The repaint key exists to stop a 15 Hz stream
// rebuilding inputs under the pointer, but a click on a select dot changes nothing the key
// watches, so without this the dot would not turn green until some other fact moved.
function repaintExperiments() {
  const el = document.getElementById("experiments-body");
  if (el) el.dataset.key = "";
  if (Object.keys(last).length) renderExperiments(last);
}

/*
 * REGISTERED EXPERIMENTS: the queue for the whole lab, in one editable table.
 *
 * It used to live on each host tab, four lists in four places for one matrix -- so comparing what
 * was queued on two machines meant clicking between them, and nothing ever showed the run order.
 * Here it is one list in the order the driver will take it.
 *
 * Label, repeats and samples are editable in place, because changing your mind about them is not
 * changing the experiment: they do not affect WHAT is measured. The CONFIG is deliberately not
 * editable -- it was captured from the controls at registration, and that is the only guarantee
 * the queue makes.
 *
 * Start Experiment sits in THIS section's header, not the results': it acts on this list, and a
 * button lives next to the thing it acts on. It is also the first thing on the page, which is the
 * right place for the one control that costs bench minutes.
 */
function registeredTable(hosts, run) {
  const ids = Object.keys(hosts).map(Number).sort((a, b) => a - b);
  const rows = [];
  for (const hid of ids) {
    const b = hosts[hid].bench || {};
    for (const e of (b.queue || [])) {
      // MEASURED points are frozen. A result is a record -- it has a timestamp, a clock-lock
      // state, and it has probably been exported -- so renaming its queue entry would leave the
      // two tables disagreeing about what the same experiment is called, and changing its sample
      // count would leave "repeats of one experiment" that are not comparable with each other.
      // Register another point instead; that is what the queue is for.
      const done = (b.results || []).filter(r => r.experiment_id === e.id).length;
      rows.push({hid, e, done, locked: done > 0});
    }
  }
  // CHRONOLOGICAL, across every device -- the order you registered them in.
  //
  // This used to group by host: all of host 1's points, then all of host 2's. That reads as an
  // arbitrary reordering, because a matrix is usually built by alternating machines -- register
  // T7000/baseline, Mini/baseline, T7000/K1, Mini/K1 -- and grouping tears those four apart into
  // two columns that no longer say what was done when.
  //
  // Sorted by `id`, not by `registered_at`: the id counter is global to the store (see
  // BenchStore._next_id) and strictly increasing, while the stamp has one-second resolution and
  // is absent on points registered before that column existed. The id is exact and always there.
  rows.sort((a, b) => a.e.id - b.e.id);
  const visible = new Set(rows.map(r => selKey(r.hid, r.e.id)));
  for (const key of expandedConfigs) if (!visible.has(key)) expandedConfigs.delete(key);
  const active = !!(run && run.active);
  const physicalPair = selectedPhysicalPair(hosts);
  const head =
    `<div class="exphead">` +
      `<div class="expidentity"><b class="secttl">Registered Experiments</b>` +
        `<span class="qmeta">${rows.length ? `${rows.length} point${rows.length > 1 ? "s" : ""} · ` +
          `${rows.reduce((a, r) => a + (r.e.repeats || 1), 0)} run${
            rows.reduce((a, r) => a + (r.e.repeats || 1), 0) > 1 ? "s" : ""}` : ``}</span>` +
      `</div>` +
      `<button class="rtab queueclear" ${rows.length && !active ? "" : "disabled"} ` +
        `onclick="clearAllExperiments()">Clear All</button>` +
      `<span class="spacer"></span>` +
      (active
        ? `<button class="btn stop" onclick="benchRunAll('stop')">Stop</button>`
        : `<button class="btn start" ${rows.length ? "" : "disabled"} ` +
          `onclick="benchRunAll('run_all')" title="Runs every point below, on every device, in ` +
          `order, repeats included. Each is launched, allowed to settle, then sampled to its ` +
          `target.&#10;&#10;` +
          `A point that has already been measured runs AGAIN and adds fresh rows — it does not ` +
          `replace the old ones. Clear results first if you want a clean table.">` +
          `Start All</button>` +
          `<button class="btn start" ${selectedExps.size ? "" : "disabled"} ` +
          `onclick="benchRunSelected()" title="Runs only the ticked points, in registration ` +
          `order. Use the dots in the first column, or Select All in its header.&#10;&#10;` +
          `This is how you re-measure something: tick a point that has already run and press ` +
          `this. It captures every repeat again and adds new rows alongside the old ones, so the ` +
          `two are there to compare.">Start Selected</button>` +
          `<button class="btn" ${physicalPair ? "" : "disabled"} ` +
          `onclick="benchValidatePhysicalSource()" title="Select exactly two measured baseline ` +
          `experiments on one device: one single-process and one distributed, each with at least ` +
          `three repeats of 2,000 samples. The dashboard previews and revalidates raw evidence ` +
          `before asking whether to update readiness. Metric-level caveats remain unchanged.` +
          `">Validate Physical Source</button>`) +
    `</div>`;

  if (!rows.length) {
    return `<div class="expcard">${head}` +
      `<p class="hint">No experiments registered yet. Go to <b>Hosts</b> to register ` +
      `experiments.</p></div>`;
  }

  return `<div class="expcard">${head}` +
    `<div class="rwrap"><table class="res regtable"><thead><tr>` +
      // CONFIGURATION SECOND, right after the device. It is what the row IS -- the label is a
      // name someone chose for it, and a name can be blank, stale or say "test3". Reading the
      // table as "which machine, running what" puts the two facts that identify a point side by
      // side, and pushes the bookkeeping columns to the right where they are scanned, not read.
      // Selection. The HEADER IS THE BUTTON, because "Select All" is the only thing anyone wants
      // to do to a whole column of tick marks and a separate control for it would be a second
      // thing to find. It toggles: pressing it again clears, which is what you reach for after
      // selecting all and changing your mind.
      `<th class="selcol"><button class="selall" onclick="toggleSelectAll()" ` +
      `title="Select or clear every point below.">` +
      `${rows.length && rows.every(r => selectedExps.has(selKey(r.hid, r.e.id)))
          ? "Unselect All" : "Select All"}</button></th>` +
      // No angle brackets in the tooltip: this is an HTML attribute, and "&lt;device&gt;-&lt;n&gt;"
      // would be the only way to write the obvious phrasing safely. Naming the example instead is
      // clearer anyway.
      `<th title="A short handle for this point — T7000-1, T7000-2, and so on. Type over it to ` +
      `name it something meaningful; clear it to go back to the default. The device part is ` +
      `resolved when the table is drawn, so renaming a machine in Settings relabels its points.` +
      `">Label</th>` +
      `<th title="When this point was registered. The queue survives a dashboard restart, so a ` +
      `point can sit here for days -- and whether you registered it before or after you changed ` +
      `something is not answerable from its label.">Registered</th>` +
      `<th>Device Name</th><th class="cfgcol">Configuration</th>` +
      `<th title="How many times to run this point">Repeats</th>` +
      `<th title="Samples captured per run, after the settle window">Samples</th>` +
      `<th></th>` +
    `</tr></thead><tbody>` +
    rows.map(({hid, e, done, locked}) => {
      const off = (active || locked) ? "disabled" : "";
      const why = active
        ? "A benchmark is running."
        : locked
        ? `Measured ${done} time(s) — frozen. A result is a record: renaming it would leave this `
          + `table and the results disagreeing, and changing its sample count would make its own `
          + `repeats incomparable. Register another point instead.`
        : "";
      const sel = selectedExps.has(selKey(hid, e.id));
      const configExpanded = expandedConfigs.has(selKey(hid, e.id));
      const configText = describeCfg(e.config || {}) + ` · Graphical Desktop ${
        e.graphics_expected === true ? "ON" :
        e.graphics_expected === false ? "OFF" : "unattested"
      }`;
      // data-exp links this row to its result rows for the hover highlight -- see linkHover().
      return `<tr class="explink${locked ? " reglocked" : ""}" ` +
      `data-exp="${selKey(hid, e.id)}">` +
      `<td class="selcol"><span class="seldot${sel ? " on" : ""}" ` +
        `onclick="toggleExpSel(${hid},${e.id})" ` +
        `title="${sel ? "Selected — click to deselect" : "Click to select for Start Selected"}">` +
        `</span></td>` +
      // The box shows the RESOLVED name but holds the STORED one on change: typing turns an
      // auto-labelled point into a named one, and clearing the box hands it back to the default
      // rather than leaving a row with no name at all.
      `<td><input class="txt regedit" value="${esc(expLabel(hid, e.label, e.seq))}" ${off} ` +
        `title="${esc(why)}" onchange="editExp(${hid},${e.id},'label',this.value)"></td>` +
      // Points registered before this column existed have no stamp. "—" says so rather than
      // inventing one from the id, which is monotonic but carries no wall-clock meaning.
      `<td class="na regwhen">${esc(e.registered_at || "—")}</td>` +
      `<td class="lbl">${esc(hostName(hid))}</td>` +
      // The configuration is shown, not offered: it is what makes the row reproducible.
      // No tooltip. It used to carry the raw JSON, which is the same information in a form nobody
      // reads -- the cell already says it in words, and a hover that repeats the visible text as
      // machine syntax is noise. The full config is one export away.
      `<td class="lbl qmeta cfgcol regcfg${configExpanded ? " expanded" : ""}">` +
        `<div class="regcfgtext">${esc(configText)}</div>` +
        `<button class="regcfgexpand" type="button" aria-expanded="${configExpanded}" ` +
          `onclick="toggleRegisteredConfig(${hid},${e.id})">` +
          `<span aria-hidden="true">${configExpanded ? "▾" : "▸"}</span> ` +
          `${configExpanded ? "collapse" : "click to expand"}</button></td>` +
      `<td><input class="txt num regedit" type="number" min="1" max="20" value="${e.repeats}" ` +
        `${off} title="${esc(why)}" onchange="editExp(${hid},${e.id},'repeats',this.value)"></td>` +
      `<td><input class="txt num regedit" type="number" min="100" step="100" ` +
        `value="${e.samples}" ${off} title="${esc(why)}" ` +
        `onchange="editExp(${hid},${e.id},'samples',this.value)"></td>` +
      `<td>${done ? `<span class="okpill" title="This point has been measured ${done} time(s). ` +
        `Its rows are in the results below.">measured</span>` : ``}` +
        `${active ? `` : `<button class="qdel" title="remove" ` +
        // ORDER MATTERS: stringify FIRST, then escape. JSON.stringify adds real double quotes,
        // so escaping before it leaves those quotes raw inside an onclick="..." attribute -- the
        // attribute ends at the first one and the handler is cut off mid-call ("Unexpected end of
        // input"). Escaping after turns them into &quot; and the attribute survives.
        `onclick="removeExp(${hid},${e.id},${esc(JSON.stringify(e.label))})">✕</button>`}</td></tr>`;
    }).join("") +
    `</tbody></table></div></div>`;
}

// A short human summary of a registered configuration, for the column that says what a row will
// actually run. Names only what is ON -- a label listing every default reads as noise, and the
// full config is one hover away.
function describeCfg(c) {
  const bits = [];
  // INGEST FIRST, and only the part belonging to the captured source. This column could not say
  // anything about ingest until `source` was captured: a synthetic host's config also carries
  // video_* (staged defaults it will never use), so with no source to select on, printing them
  // would have been guessing. Now the row can state which path it measured, which is the whole
  // reason transport is sweepable.
  if (c.source === "sim") {
    const payloadBytes = c.sim_bytes > 0 ? c.sim_bytes
      : (c.sim_width && c.sim_height ? c.sim_width * c.sim_height * 4 : null);
    bits.push(`sim ${c.sim_transport || "memory"}` +
              (c.sim_width ? ` ${c.sim_width}×${c.sim_height}` : ``) +
              (c.sim_fps ? `@${c.sim_fps}` : ``) +
              (payloadBytes != null ? ` · payload ${payloadBytes} B` : ``) +
              (c.sim_chunk != null && ["udp", "tcp"].includes(c.sim_transport)
                ? ` · chunk ${c.sim_chunk} B` : ``));
  } else if (c.source === "v4l2") {
    bits.push(`usb ${c.video_format || "MJPG"}` +
              (c.video_width ? ` ${c.video_width}×${c.video_height}@${c.video_fps}` : ``));
  } else if (c.source === "roce") {
    // `auto` IS printed, unlike most defaults. Transport is the axis this column exists to make
    // visible, and "hsb" alone leaves you unable to tell a row that chose auto from a row
    // registered before the setting existed -- which is exactly the comparison the column is for.
    // It also is not really a value: auto resolves on the device to roce or sockets depending on
    // whether an RDMA device is present, so two `auto` rows on different machines can be two
    // different transports. Saying so is the honest version.
    bits.push(`hsb ${c.transport || "auto"}` +
              (c.hsb_digital_gain != null || c.digital_gain != null
                ? ` · digital gain ${c.hsb_digital_gain ?? c.digital_gain}` : ``) +
              (c.exposure != null ? ` · exposure ${c.exposure}` : ``) +
              (c.analog_gain != null ? ` · analog gain ${c.analog_gain}` : ``));
  }
  bits.push(c.kernel === "nbody" ? `nbody ${fmtK(c.bodies || 0)}`
          : c.kernel === "off" ? "no kernel" : "roi");
  // The AI antagonist, stated either way. "no AI" is not a default worth hiding -- it is half of
  // the comparison this lab exists to make, and a blank where it should be reads as "unknown".
  const aiEnabled = !!(c.load || c.show_depth || c.depth);
  bits.push(aiEnabled ? `${(c.ai_model || "AI").replace("DA3-", "")}@${c.ai_size}` : "no AI");

  // KNOBS SPELLED OUT, never "K1+K2".
  //
  // This column is now the only description of a point, and it is what gets read aloud, pasted
  // into a report and compared against a row someone else produced. "K1,K2" means nothing without
  // our spec, and these are the same words printed on the buttons that set them -- so a row can be
  // traced back to the control that produced it without a decoder ring.
  //
  // Canonical agent requests carry `knobs`; browser booleans are a legacy presentation fallback.
  // New registrations validate that both forms agree, so the one human description can never say
  // "no knobs" while the launcher runs K3.
  const canonicalKnobs = typeof c.knobs === "string"
    ? new Set(c.knobs.split(",").filter(Boolean)) : null;
  const knobOn = (token, legacy) => canonicalKnobs ? canonicalKnobs.has(token) : !!legacy;
  const knobs = [];
  // Fine-grained requests supersede the released K1/K2 labels. K3 remains an independent GPU
  // partition control and therefore stays in the compact knob list.
  if (!c.scheduling && knobOn("k1", c.rtos)) knobs.push("RT Scheduler");
  if (!c.scheduling && knobOn("k2", c.pin)) knobs.push("Pinned Cores");
  if (knobOn("k3", c.greenctx)) {
    knobs.push(c.critical_sms ? `Green Context ${c.critical_sms} SM` : "Green Context");
  }
  bits.push(knobs.length ? knobs.join(" + ") : "no knobs");
  if (c.scheduling && typeof c.scheduling === "object") {
    bits.push(describeScheduling(c.scheduling));
  }

  // Topology and the two viewers. Named only when ON: these are genuinely off in almost every
  // row, and a column that ends "· single process · no MPS · no viewers" every time buries the
  // three or four bits that actually differ between two points.
  const app = applicationById(c.application_id) || applicationForTopology(!!c.distributed);
  if (app) bits.push(app.topology === "distributed" ? `distributed: ${app.label}` : app.label);
  else if (c.distributed) bits.push("distributed");
  if (c.mps) bits.push("MPS");
  const camera = "show_camera" in c ? !!c.show_camera : !!c.cam;
  const depth = "show_depth" in c ? !!c.show_depth : !!c.depth;
  if (camera && depth) bits.push("camera + depth view");
  else if (camera) bits.push("camera view");
  else if (depth) bits.push("depth view");
  return bits.join(" · ");
}

function describeScheduling(cfg) {
  const scheduler = cfg.scheduler || {};
  const parts = [];
  if (scheduler.type === "greedy") {
    parts.push(`Greedy ${scheduler.greedy?.check_recession_period_ms ?? 0} ms`);
  } else {
    parts.push(`EBS ${scheduler.event_based?.worker_threads ?? "?"} workers`);
    const dispatcher = cfg.dispatcher || {};
    parts.push(dispatcher.policy === "other"
      ? `dispatcher normal${dispatcher.cpu == null ? "" : `@CPU${dispatcher.cpu}`}`
      : `dispatcher ${(dispatcher.policy || "?").toUpperCase()} ${dispatcher.priority}` +
        `${dispatcher.cpu == null ? "" : `@CPU${dispatcher.cpu}`}`);
  }
  for (const [name, label] of [["critical", "Critical"], ["ai", "AI"]]) {
    const role = (cfg.roles || {})[name] || {};
    const flow = (cfg.branch_flow || {})[name] || {};
    let text = role.pool === "dedicated" ? "dedicated " : "";
    text += role.policy === "other" ? "normal" : (role.policy || "?").toUpperCase();
    if (role.priority != null) text += ` ${role.priority}`;
    if ((role.cpu_set || []).length) text += `@CPU${role.cpu_set.join(",")}`;
    text += `/${(flow.mode || "backpressure").replace("_", " ")}`;
    if ((flow.capacity || 1) !== 1) text += `×${flow.capacity}`;
    parts.push(`${label} ${text}`);
  }
  parts.push(cfg.pm_qos_latency_us == null ? "PM-QoS off" :
    `PM-QoS ${cfg.pm_qos_latency_us}µs`);
  return parts.join(" · ");
}

// Result tooltips describe what the verified sidecar says actually ran. Queue rows have no
// effective manifest yet and remain requested descriptions. This matters most for HSB `auto`,
// which can resolve to RoCE on one device and sockets on another while the saved request is the
// same string.
function resultDescriptionConfig(result) {
  const requested = Object.assign({}, result.config || {});
  const e = result.effective_config || {};
  if (!e.effective_source) return requested;
  const source = {hsb: "roce", v4l2: "v4l2", sim: "sim"}[e.effective_source];
  Object.assign(requested, {
    source: source || requested.source,
    application_id: e.application_id || requested.application_id,
    distributed: e.topology ? e.topology === "distributed" : requested.distributed,
    kernel: e.kernel ?? requested.kernel,
    bodies: e.bodies ?? requested.bodies,
    load: e.load ?? requested.load,
    show_camera: e.show_camera ?? requested.show_camera,
    show_depth: e.show_depth ?? requested.show_depth,
    ai_model: e.ai_model || requested.ai_model,
    ai_size: e.ai_input_size ?? requested.ai_size,
    mps: e.cuda_mps_active ?? requested.mps,
    critical_sms: e.critical_sms > 0 ? e.critical_sms : requested.critical_sms,
    knobs: Number.isInteger(e.knobs_effective)
      ? [["k1", 2], ["k2", 4], ["k3", 8]].filter(([, bit]) => e.knobs_effective & bit)
          .map(([name]) => name).join(",")
      : requested.knobs,
    scheduling: e.scheduling_effective || requested.scheduling,
  });
  if (source === "roce") {
    Object.assign(requested, {transport: e.transport, hsb_digital_gain: e.digital_gain,
                              exposure: e.exposure, analog_gain: e.analog_gain});
  } else if (source === "v4l2") {
    Object.assign(requested, {video_format: e.video_format, video_width: e.width,
                              video_height: e.height, video_fps: e.fps});
  } else if (source === "sim") {
    const achievedBytes = Number.isFinite(e.width) && Number.isFinite(e.height)
      ? e.width * e.height * 4 : requested.sim_bytes;
    Object.assign(requested, {sim_transport: e.sim_transport, sim_width: e.width,
                              sim_height: e.height, sim_bytes: achievedBytes,
                              sim_fps: e.fps, sim_chunk: e.sim_chunk});
  }
  return requested;
}

// Editing a registered point. Only the three fields that do not change WHAT is measured; the
// server refuses while a run is active, because the driver expanded the queue into points when it
// started and an edit now would show in the table without changing what is being measured.
// Removing a registered point asks first. It is one click, it is next to two editable fields you
// might have been aiming for, and what it destroys took a deliberate act to create -- a
// configuration staged in the controls and captured. Undo would be better; a question is cheap.
async function removeExp(hostId, expId, label) {
  if (!confirm(`Remove "${label}" from ${hostName(hostId)}'s queue?\n\n` +
               `Any measurements already taken for it are kept.`)) return;
  try {
    await benchPost(hostId, {action: "unregister", id: expId});
    toast("Experiment removed", label);
  } catch (err) {
    toast("Could not remove experiment", err.message || String(err));
  }
}

async function editExp(hostId, expId, field, value) {
  const body = {action: "update_exp", id: expId};
  body[field] = field === "label" ? value : (parseInt(value, 10) || 0);
  try {
    await benchPost(hostId, body);
  } catch (err) {
    toast("Could not update experiment", err.message || String(err));
  }
}

function renderExperiments(hosts) {
  const ids = Object.keys(hosts).map(Number).sort((a, b) => a - b);
  const run = ids.map(h => (hosts[h].bench || {}).run).find(r => r && r.active) || null;

  // MEASURED rows only. What is merely queued is the section above, in the order it will run --
  // showing it here too would be the same list twice, once full of dashes.
  //
  // A result whose experiment has since been unregistered still belongs here: the run happened,
  // and dropping measured rows because the queue was tidied is the worst kind of quiet data loss.
  // That is also why this table is not derived from the queue at all any more.
  const rows = [];
  for (const hid of ids) {
    const b = hosts[hid].bench || {queue: [], results: []};
    for (const r of (b.results || [])) {
      // The label here is ALWAYS the RECORDED one, never the queue's current one.
      //
      // A measured row is a record: it has a timestamp, a clock-lock state, a configuration, and
      // it has very likely already been exported to CSV. Renaming the queue entry afterwards must
      // not reach back and relabel it -- that would silently rewrite history, and a table someone
      // printed last week would stop matching the dashboard.
      //
      // The consequence is deliberate and visible: rename a point after one repeat has run and
      // the next repeat records under the new name, so the same experiment shows two names. That
      // is the truth about what happened.
      const exp = (b.queue || []).find(e => e.id === r.experiment_id);
      // WHICH ATTEMPT this is at the same (experiment, repeat). Re-running a measured point adds
      // rows rather than overwriting them -- see the note on the Start buttons -- so without this
      // the table shows what look like duplicates: two rows both saying "2/3", same label, same
      // configuration, different numbers, and nothing on screen explaining why.
      //
      // Counted at render time from the rows already seen, not stored, because it is a fact about
      // the LIST rather than about the row: delete an earlier result and the ones after it really
      // are the first and second attempts now.
      const attempt = rows.filter(x => x.res && x.hid === hid
                                    && x.exp.id === r.experiment_id && x.rep === r.repeat).length + 1;
      rows.push({hid, res: r, rep: r.repeat, attempt,
                 // `seq` comes from the RESULT, not from the queue entry: an auto-labelled point
                 // whose queue entry has since been deleted must still be able to name itself.
                 exp: {id: r.experiment_id, label: r.label, seq: r.seq, repeats: r.repeats,
                       samples: r.samples_target, config: r.config},
                 orphan: !exp});
    }
  }
  // EVERY REGISTERED REPEAT THAT HAS NOT RUN YET gets a row too, so the table exists from the
  // moment something is registered rather than appearing only once a number arrives.
  //
  // That matters more than it sounds. The two tables are the same list seen twice -- what you
  // asked for, and what came back -- and a results table that is simply absent until the first
  // point finishes gives you nothing to look at during the minutes when you most want to know
  // whether anything is happening. A row per outstanding repeat, reading n/a, also makes the
  // SHAPE of the run visible before it starts: how many rows are coming, on which machines.
  for (const hid of ids) {
    const b = hosts[hid].bench || {queue: [], results: []};
    for (const e of (b.queue || [])) {
      const done = (b.results || []).filter(x => x.experiment_id === e.id).length;
      for (let rep = done + 1; rep <= (e.repeats || 1); rep++) {
        rows.push({hid, res: null, rep,
                   exp: {id: e.id, label: e.label, seq: e.seq, repeats: e.repeats,
                         samples: e.samples, config: e.config}});
      }
    }
  }
  // THE POINT BEING MEASURED RIGHT NOW, when it is not already one of the rows above.
  //
  // The loop above generates a row per OUTSTANDING repeat -- `done + 1 .. repeats` -- which is
  // empty for a point that has already been measured its full number of times. So pressing Start
  // on a finished point showed nothing at all until its new result landed, minutes later: the
  // table looked like the button had done nothing, which is exactly when a person presses it
  // again. Re-running is a first-class action (it is how you check whether a number was real), so
  // it needs a row from the moment it starts.
  if (run && run.active && run.point) {
    const already = rows.some(r => !r.res && r.hid === run.host_id
                                && expLabel(r.hid, r.exp.label, r.exp.seq) === run.point
                                && r.rep === run.repeat);
    if (!already) {
      const b = (hosts[run.host_id] || {}).bench || {queue: [], results: []};
      const e = (b.queue || []).find(x =>
        expLabel(run.host_id, x.label, x.seq) === run.point);
      if (e) {
        // Numbered as the next attempt at this repeat, so it reads "·2" beside the row it is
        // about to sit next to rather than looking like a duplicate of it.
        const prior = (b.results || []).filter(x => x.experiment_id === e.id
                                                 && x.repeat === run.repeat).length;
        rows.push({hid: run.host_id, res: null, rep: run.repeat || 1,
                   attempt: prior + 1,
                   exp: {id: e.id, label: e.label, seq: e.seq, repeats: e.repeats,
                         samples: e.samples, config: e.config}});
      }
    }
  }

  // Registration order, then repeat: the same order the driver will take them, and the same order
  // the registered table above is in -- so the two read down the page together. Array.sort is
  // stable, so a live re-run row pushed last stays below the measured rows it shares a key with.
  rows.sort((a, b) => (a.exp.id - b.exp.id) || (a.rep - b.rep));

  const el = document.getElementById("experiments-body");
  // Names are in the key because they are resolved at render time: renaming a device in Settings
  // has to relabel its rows, and without this the table would keep the old name until the next
  // time something else about it changed.
  const key = JSON.stringify([rows.map(r => [r.hid, r.exp.id, r.rep, !!r.res]),
                              // The registered table is drawn from here too, and its label /
                              // repeats / samples are editable -- without them an edit would save
                              // and then not appear until something else moved.
                              ids.map(h => [hostName(h),
                                ((hosts[h].bench || {}).queue || [])
                                  .map(e => [e.id, e.label, e.seq, e.repeats, e.samples])]),
                              run && [run.phase, run.index, run.repeat, run.captured, run.message],
                              // Selection is drawn, so it has to be in the key -- otherwise a tick
                              // arriving right after a click would repaint from unchanged data and
                              // wipe the dot the user just turned green.
                              [...selectedExps].sort(),
                              expStat]);
  if (el.dataset.key === key) return;
  el.dataset.key = key;

  if (!rows.length) {
    // Only when the WHOLE LAB is empty -- nothing registered and nothing ever measured. Once a
    // point exists the table is drawn, with its cells reading n/a, because "what is coming" is
    // as much of an answer as "what arrived".
    el.innerHTML = registeredTable(hosts, run) +
      `<div class="expcard"><div class="exphead"><b class="secttl">Results</b></div>` +
      `<p class="hint">Nothing registered yet. Go to <b>Hosts</b>, dial in a configuration and ` +
      `press <b>Register Experiment</b>.</p>` +
      `</div>`;
    return;
  }

  const M = expStat;   // p50 | p99 | mean | std | max | jitter, from the table selector
  const running = (r) => run && run.active && run.host_id === r.hid
                         && run.point === expLabel(r.hid, r.exp.label, r.exp.seq)
                         && run.repeat === r.rep;

  /*
   * ABSOLUTE JITTER = max - min. The full observed spread of a run.
   *
   * Derived rather than stored: `summarize()` already records both ends, and adding a field for
   * their difference would be a second place for the same fact to be computed -- including in the
   * CSV, where min and max are already columns and a reader can subtract them.
   *
   * It answers a different question from std. std says how wide the distribution usually is;
   * abs jitter says how bad it EVER got, which is the number a control engineer budgets against.
   * A run can have a tiny std and a terrible abs jitter -- one 40 ms stall in 2000 frames barely
   * moves the standard deviation and is exactly the event that breaks a control loop.
   */
  const statOf = (s) => (M === "jitter"
    ? (s.max != null && s.min != null ? s.max - s.min : null)
    : s[M]);

  const cell = (r, metric) => {
    // THREE DISTINCT STATES, and the table must not blur them:
    //   capturing   this cell is being filled right now
    //   n/a         no number, and none is coming -- either not run yet, or this machine cannot
    //               produce this span at all (the webcam path has no hardware timestamp)
    //   a number    measured
    if (!r.res) {
      return running(r) ? `<td class="capturing">capturing…</td>` : `<td class="na">n/a</td>`;
    }
    const q = (r.res.metric_qualifications || {})[metric.metricId] || {};
    const reasons = (q.reasons || []).join("\n");
    if (q.status === "unavailable") {
      return `<td class="na" title="${esc(reasons || metric.unavailableReason)}">n/a</td>`;
    }
    const s = (r.res.spans || {})[metric.field];
    if (!s) return `<td class="na" title="${esc(reasons)}">n/a</td>`;
    const v = statOf(s);
    return `<td class="mq-${esc(q.status || "unknown")}" title="${esc(reasons)}">` +
      `${v != null ? v.toFixed(2) : "n/a"}</td>`;
  };
  const statusOf = (r) => {
    // A row that aborted, fell short of its sample target, or was taken on an unlocked GPU is not
    // comparable with its neighbours, and that has to be visible where the numbers are rather than
    // in a footnote nobody reads once there is a table on screen.
    //
    // The rest of the provenance -- sample count, dropped frames, share over budget, when -- hangs
    // off the "done" pill as a tooltip instead of its own columns. Those numbers say whether the
    // row can be TRUSTED, which is a question you ask about one row at a time; the metrics are
    // what you compare DOWN a column, and giving both equal width would bury the comparison.
    if (r.res) {
      if (r.res.aborted) {
        const userAborted = r.res.outcome === "aborted" ||
          (!r.res.outcome && r.res.aborted === "stopped by user");
        if (userAborted) {
          return `<span class="rflag aborted" ` +
            `title="Stopped by user; no valid result.">Aborted</span>`;
        }
        const reason = `${r.res.aborted}\nCheck the host Logs section for device details.`;
        return `<span class="rflag bad" title="${esc(reason)}">Failed</span>`;
      }
      const g = (r.res.spans || {}).compute || {};
      const aiDrops = r.res.ai_admission_drops;
      const aiAttempts = r.res.ai_input_attempts;
      const aiDropPct = r.res.ai_admission_drop_pct;
      const aiAdmission = aiDrops == null ? ""
        : `\nAI admission: ${aiDrops} dropped of ${aiAttempts ?? "?"} inputs` +
          `${aiDropPct == null ? "" : ` (${aiDropPct}%)`}` +
          `; ${r.res.ai_admission_window || "boundary unknown"}`;
      const why =
        `n = ${g.n ?? 0} of ${r.res.samples_target ?? "?"} samples\n` +
        `dropped: ${r.res.gaps ?? 0} frames\n` +
        `over budget: ${r.res.deadline_miss_pct == null ? "n/a"
          : r.res.deadline_miss_pct + "% of " + (r.res.budget_ms ?? 16.67) + " ms"}\n` +
        `measured: ${r.res.at || "?"}` + aiAdmission;
      const qualification = r.res.qualification || (r.res.aborted ? "invalid" : "experimental");
      const qualificationReasons = (r.res.qualification_reasons || []).join("\n");
      const qualificationTip = `${why}\n${qualificationReasons}`;
      const pill = qualification === "comparison-grade"
        ? `<span class="okpill" title="${esc(qualificationTip)}">Comparable</span>`
        : qualification === "invalid"
        ? `<span class="rflag bad" title="${esc(qualificationTip)}">Invalid</span>`
        : `<span class="rflag" title="${esc(qualificationTip)}">Diagnostic only</span>`;
      const attestation = r.res.graphics_attestation || {};
      const gdmState = r.res.graphics_enabled === true ? "ACTIVE"
        : r.res.graphics_enabled === false ? "INACTIVE" : "UNKNOWN";
      const gdmStatus = attestation.status || "legacy/unattested";
      const gdmTip =
        `Graphical Desktop requested: ${r.res.graphics_expected === true ? "ON"
          : r.res.graphics_expected === false ? "OFF" : "unknown"}\n` +
        `GDM service observed: ${gdmState.toLowerCase()}\n` +
        `attestation: ${gdmStatus}\n` +
        `before: ${attestation.before_observed_at ?? "?"}\n` +
        `capture: ${attestation.capture_started_at ?? "?"} → ` +
          `${attestation.capture_ended_at ?? "?"}\n` +
        `after: ${attestation.after_observed_at ?? "?"}`;
      return pill +
        (gdmStatus === "verified" ? `` :
          `<span class="rflag gdmflag" title="${esc(gdmTip)}">` +
          `Desktop state unverified</span>`) +
        (aiDrops > 0
          ? `<span class="rflag" title="${esc(
              `${aiDrops} AI inputs were intentionally rejected while inference was busy; ` +
              `${r.res.ai_acceptance_pct ?? "?"}% were accepted in the exact counter window.`
            )}">AI DROP</span>` : ``) +
        (r.res.short && !r.res.aborted
          ? `<span class="rflag" title="The capture stopped before reaching its sample target — ` +
            `usually the pipeline dropping frames because it is over budget.">SHORT</span>` : ``) +
        (r.res.clocks && (r.res.clocks.locked !== true
                         || r.res.clocks.evidence_status !== "verified")
          ? `<span class="rflag" title="${esc(
              `GPU clock evidence was not verified for this run, so it is not comparable with ` +
              `an attested run. ${(r.res.clocks && r.res.clocks.reason) || ""}`
            )}">CLOCK UNVERIFIED</span>` : ``);
    }
    if (running(r)) return `<span class="qmeta">${esc(run.phase)}…</span>`;
    return `<span class="qmeta">queued</span>`;
  };

  const total = run ? run.total : 0;
  const doneFrac = run
    ? Math.min(1, run.index / Math.max(1, total))
    : 0;

  el.innerHTML =
    registeredTable(hosts, run) +
    `<div class="expcard">
      <div class="exphead">
        <b class="secttl">Results</b>
        <!-- EXPORT AND CLEAR SIT WITH THE TITLE, not beside the statistic selector.
             They used to be adjacent to the p50/p99/std/max buttons, which are pressed
             constantly while reading the table -- so the two destinations one pixel away were a
             download you did not want and, worse, Clear results. Putting them at the other end
             separates "change what I am looking at" from "act on the whole result set". -->
        <button class="rtab" ${rows.some(row => row.res) ? "" : "disabled"}
          onclick="exportResults('bundle')"
          title="Download all measured results and their verification evidence">
          Download bundle ZIP</button>
        <button class="rtab" onclick="exportResults('csv')">Export CSV</button>
        <button class="rtab" onclick="exportResults('json')">Export JSON</button>
        ${run ? `` : `<button class="rtab" onclick="clearAllResults()">Clear results</button>`}
        <span class="spacer"></span>
        <span class="expmeasure">show
          ${[["p50", "median"], ["p99", "99th percentile"], ["mean", "arithmetic mean"],
             ["std", "standard deviation"],
             ["max", "worst single frame"],
             ["jitter", "absolute jitter — max minus min, the full observed spread. std says how " +
                        "wide the distribution usually is; this says how bad it ever got, which " +
                        "is what a control loop has to budget for."]].map(([m, tip]) =>
            `<button class="mbtn${m === M ? " on" : ""}" title="${esc(tip)}" ` +
            `onclick="setExpStat('${m}')">${m === "jitter" ? "abs jitter" : m}</button>`).join("")}
        </span>
      </div>
      ${run ? `<div class="bprog"><span class="phase">${run.phase}</span>
          <span>${run.point ? esc(run.point) : ""}</span>
          ${run.total ? `<span class="qmeta">point ${Math.min(run.index + 1, run.total)}/${run.total}${run.repeat ? ` · repeat ${run.repeat}` : ""}</span>` : ""}
          <span class="bbar${run.phase === "capturing" ? " active" : ""}"><i style="width:${(doneFrac * 100).toFixed(1)}%"></i></span>
          ${run.message ? `<span class="qmeta">${esc(run.message)}</span>` : ""}</div>` : ""}
      <div class="rwrap"><table class="res"><thead><tr>
        <th title="Hover a row's label for the configuration it ran with.">Label</th>
        <th>Rep</th>
        <th title="When this row was captured. The queue survives a dashboard restart and a point
can be re-run days later, so 'which of these two numbers is the newer one' is not answerable from
the rest of the row.">Measured</th>
        ${BENCHMARK_MEASURES.map(metric => `<th title="${esc(metric.subtitle)}">${esc(metric.label)}` +
          `<br><span class="unit">${M} ms</span></th>`).join("")}
        <th>Status</th>
      </tr></thead><tbody>` +
      rows.map(r =>
        `<tr class="explink${running(r) ? " rrun" : ""}" ` +
        `data-exp="${selKey(r.hid, r.exp.id)}">` +
        // JUST THE LABEL, with the configuration on hover -- the SAME sentence the Registered
        // table prints, from the same function, so the two can never describe one point
        // differently. Not JSON: this is here to remind you what a row was, and machine syntax
        // makes that a decoding exercise.
        //
        // Printing the config inline instead ran wider than the four span columns put together
        // and pushed the numbers -- the thing you came to compare -- off the right of the table.
        // The device is gone from its own column for the same reason: it is in the label already
        // (T7000-1) and in this tooltip, so a third copy earned nothing.
        //
        // A row whose experiment has since been unregistered still gets a tooltip, because the
        // config travels with the result rather than being looked up in the queue.
        `<td class="lbl" title="${esc(hostName(r.hid))} — ` +
        `${esc(describeCfg(r.res ? resultDescriptionConfig(r.res) : (r.exp.config || {})))}">` +
        `${esc(expLabel(r.hid, r.exp.label, r.exp.seq))}</td>` +
        // "2/3" normally; "2/3 ·2" once the same repeat has been captured more than once. The
        // marker appears only when there IS more than one, so the common table stays quiet and the
        // moment two rows would otherwise look identical, they stop being identical.
        `<td class="na" title="${r.attempt > 1
            ? `Attempt ${r.attempt} at repeat ${r.rep}. Re-running keeps the earlier one — the `
              + `spread between two identical runs is itself a measurement.`
            : `Repeat ${r.rep} of ${r.exp.repeats}`}">` +
          `${r.rep}/${r.exp.repeats}` +
          `${r.attempt > 1 ? ` <span class="attempt">·${r.attempt}</span>` : ``}</td>` +
        // The recorded stamp, not a re-derivation. A row that has not been measured says so in
        // the same vocabulary its span cells use, so the line reads consistently across.
        `<td class="na regwhen">${r.res ? esc(r.res.at || "—")
                                        : (running(r) ? "capturing…" : "n/a")}</td>` +
        BENCHMARK_MEASURES.map(metric => cell(r, metric)).join("") +
        `<td>${statusOf(r)}</td>` +
        `</tr>`).join("") +
      `</tbody></table></div>
    </div>`;

  // After the tables exist. Attaches once and survives every later repaint, because it listens on
  // the container rather than on the rows innerHTML keeps replacing.
  linkHover();
}

// Start every device's queue, or stop whatever is running. The driver runs one host at a time --
// two machines measuring at once would contend for nothing shared, but the operator's attention
// is shared, and a sequential run is the one whose progress bar means something.
function benchRunAll(action) {
  apiJson("/benchmark", {action}).catch(err => alert(err.message || "benchmark action failed"));
}

// Results are also written to results/benchmarks/ on this machine, so clearing here loses the
// table, not the measurements — but a table someone spent bench minutes on still deserves the ask.
function clearAllResults() {
  if (confirm("Delete all benchmark results, on every device?")) benchRunAll("clear_results_all");
}

async function clearAllExperiments() {
  if (!confirm("Remove all registered experiments from every device? Existing results remain.")) {
    return;
  }
  try {
    await apiJson("/benchmark", {action: "clear_queue_all"});
    selectedExps.clear();
    repaintExperiments();
  } catch (err) {
    alert(err.message || "could not clear registered experiments");
  }
}

// Which STATISTIC the experiments table shows, across all four span columns at once.
//
// The spans are the columns, so the only choice left is p50 / p99 / mean / std / max / jitter -- and it is
// deliberately ONE choice for the whole table, because reading p50 on one row against p99 on
// another is precisely the error this page exists to prevent. p50 by default: it is the number
// people mean by "how fast is it", and the tail lives one click away.
let expStat = "p50";

function setExpStat(m) {
  expStat = m;
  const el = document.getElementById("experiments-body");
  if (el) el.dataset.key = "";     // force a repaint with the new statistic
}

function mkTab(hostId) {
  const t = document.createElement("button");
  t.className = "tab";
  // The name lives in its own span so it can be REPLACED without touching the status dot. It has
  // to be replaceable: the tab is built on first sight of a host, before its profile has arrived,
  // and the name is editable afterwards. A label written once would read "host 3" forever.
  t.innerHTML = `<span class="tdot offline" id="tab-dot-${hostId}"></span>` +
    `<span class="tname" id="tab-name-${hostId}">${esc(hostName(hostId))}</span>`;
  t.onclick = () => setActive(hostId);
  document.getElementById("tabs").appendChild(t);
  tabs[hostId] = t;
}

// Resize every descriptor-backed plot to its live container width and repaint its histogram. uPlot needs an
// explicit pixel width (it won't follow the container), and the hist canvas only recomputes
// its backing size when drawn — so both must be re-fit on tab-switch and on window resize.
// Only the visible pane has non-zero container widths, so we only fit the active host.
function fitPane(hostId) {
  const p = panes[hostId], h = last[hostId];
  if (!p) return;
  for (const metric of MEASURES) {
    const plot = p.plots[metric.key];
    const cont = document.getElementById(`chart-${metric.key}-${hostId}`);
    if (cont && cont.clientWidth > 0) plot.setSize({width: cont.clientWidth, height: plot.height});
  }
  if (h) {
    for (const metric of MEASURES) {
      const stats = h[`stats_${metric.field}`] ||
        (metric.metricId === "critical_compute" ? h.stats : {}) || {};
      drawHist(p.hists[metric.key], h[`chart_${metric.field}`] || [], stats.p99 || 0, metric.color);
    }
  }
}

function measureApplicationKey(h) {
  const app = h && applicationById(h.application_id);
  if (app) return app.id;
  return h && h.runner_adapter === "host-span-artifact" ? "__untrusted_artifact__" : "__reference__";
}

// Preserve the application's DECLARED order. Catalog order normally agrees, but custom app authors
// own metric_ids and "first declared metric" is the deterministic observer default contract.
function declaredMeasures(h) {
  const app = h && applicationById(h.application_id);
  if (!app) {
    // An invalid custom manifest has no trusted metric identity, so drawing reference tabs would
    // relabel rejected bytes. A legacy/unknown reference host keeps the stable reference surface.
    return h && h.runner_adapter === "host-span-artifact" ? [] : BENCHMARK_MEASURES;
  }
  const byId = new Map(MEASURES.map(metric => [metric.metricId, metric]));
  return (app.metric_ids || []).map(id => byId.get(id)).filter(Boolean);
}

function defaultMeasureForHost(h, measures) {
  if (!measures.length) return null;
  const app = h && applicationById(h.application_id);
  if (!app || app.runner_adapter !== "host-span-artifact") {
    const reference = measures.find(metric => metric.key === DEFAULT_REFERENCE_MEASURE_KEY);
    if (reference) return reference.key;
  }
  return measures[0].key;
}

function selectedMeasureForHost(hostId, h = last[hostId]) {
  const p = panes[hostId];
  const measures = declaredMeasures(h);
  if (!p || !measures.length) return null;
  const supported = new Set(measures.map(metric => metric.key));
  const appKey = measureApplicationKey(h);
  const selections = p.measureByApplication || (p.measureByApplication = {});
  let selected = selections[appKey];
  if (!supported.has(selected)) selected = defaultMeasureForHost(h, measures);
  selections[appKey] = selected;
  return selected;
}

// Render only metrics the observed application declares. A declared metric whose source cannot
// produce it remains visible and dimmed, so the user can still click it and read the exact reason.
function renderMeasureTabs(hostId, avail) {
  const bar = document.getElementById(`mtabs-${hostId}`);
  if (!bar) return;
  const h = last[hostId];
  const measures = declaredMeasures(h);
  const selected = selectedMeasureForHost(hostId, h);
  // Rebuild ONLY when the strip's content would actually change.
  //
  // This used to run on every stream tick, replacing the buttons several times a second. A mouse
  // click only fires when mousedown and mouseup land on the SAME element, so the buttons were
  // being destroyed between the two and the click event never completed -- the tabs were
  // unclickable by mouse while keyboard activation (Enter on a focused button) still worked,
  // because that is instantaneous. It also stole focus back to the first tab on every rebuild,
  // which looked like the page flashing.
  const key = `${measureApplicationKey(h)}|${selected || ""}|` +
    measures.map(m => `${m.key}:${avail[m.key] ? "0" : "1"}`).join("|");
  const p = panes[hostId];
  if (p && p.lastMeasureKey === key) { applyMeasure(hostId); return; }
  if (p) p.lastMeasureKey = key;
  const button = m => {
    const off = avail[m.key] ? " dim" : "";
    const on = m.key === selected ? " on" : "";
    return `<button class="mtab${on}${off}" style="--measure-color:${m.color}" ` +
           `onclick="setMeasure(${hostId},'${m.key}')" ` +
           `title="${esc(off ? avail[m.key] : m.label)}">` +
           `<span class="mdot"></span>${m.label}</button>`;
  };
  const primary = measures.filter(m => m.uiGroup !== "technical");
  const technical = measures.filter(m => m.uiGroup === "technical");
  bar.innerHTML = primary.map(button).join("") +
    (technical.length ? `<details class="metricdetails"${technical.some(m => m.key === selected) ? " open" : ""}>` +
      `<summary>Technical details</summary><span class="metricdetailtabs">` +
      technical.map(button).join("") + `</span></details>` : "") +
    (measures.some(metric => metric.lockScale) ?
    // THE Y-LOCK, at the end of the tab strip rather than adrift at the bottom of the page.
    //
    // It belongs to the charts, so it goes with the control that chooses which chart you are
    // looking at. It had ended up below the Logs section, which put it further from what it acts
    // on than any other control on the page.
    //
    // Labelled for what it ACTUALLY does. It was "lock scale (fixed across tabs, for comparison)",
    // which claims more than the code delivers: only the descriptor-marked critical-host-path
    // chart is passed this flag; every other metric auto-scales. It earns its place there, which is
    // the one you flip between devices to compare -- an axis that rescales on every switch makes
    // two machines look alike when they are not.
    `<label class="ylock tip" data-tip="Freezes the CRITICAL HOST PATH chart's y-axis so switching ` +
    `between devices does not rescale it -- otherwise two machines with very different latencies ` +
    `draw identical-looking curves.&#10;The other metric charts always auto-scale.">` +
    `<input type="checkbox" id="lockY-${hostId}" ${lockY ? "checked" : ""} ` +
    `onchange="setLockY(this.checked)"> lock host-path y-axis</label>` : "");
  applyMeasure(hostId);
}

// One global setting, drawn once per pane. Writing it back to every checkbox keeps the panes
// agreeing without a re-render: they are all showing the same flag.
function setLockY(on) {
  lockY = on;
  document.querySelectorAll('input[id^="lockY-"]').forEach(b => { b.checked = on; });
}

function applyMeasure(hostId) {
  const p = panes[hostId];
  if (!p) return;
  const selected = selectedMeasureForHost(hostId);
  let becameVisible = false;
  for (const m of MEASURES) {
    const row = p.el.querySelector(`#mrow-${m.key}-${hostId}`);
    if (!row) continue;
    const want = m.key === selected;
    if (want && !row.classList.contains("mshow")) becameVisible = true;
    row.classList.toggle("mshow", want);
  }
  // EVERY plot is constructed while its row is display:none, so uPlot sizes them all to width 0
  // and they render as blank. Nothing re-fits them unless the user switches tab or resizes the
  // window, which is why the charts came up empty. Re-fit on the frame after a row becomes
  // visible, once layout has actually given it a width.
  // No activeHost guard: fitPane already skips containers with zero width, so calling it for a
  // background pane is harmless -- whereas skipping it on the very first render (before
  // setActive has run) is exactly how the charts came up blank.
  if (becameVisible) {
    requestAnimationFrame(() => fitPane(hostId));
  }
}

function setMeasure(hostId, key) {
  // Compatibility with old console/bookmark calls; normal UI calls always include the source host.
  if (key === undefined) { key = hostId; hostId = activeHost; }
  if (hostId == null || !last[hostId]) return;
  const sourceMeasures = declaredMeasures(last[hostId]);
  if (!sourceMeasures.some(metric => metric.key === key)) return;

  // A click remains synchronized across comparable panes, but cannot make a disjoint application
  // display an unsupported active tab. Incompatible panes preserve their own prior/default choice.
  for (const id in panes) {
    const h = last[id];
    if (!h || !declaredMeasures(h).some(metric => metric.key === key)) continue;
    const p = panes[id];
    const selections = p.measureByApplication || (p.measureByApplication = {});
    selections[measureApplicationKey(h)] = key;
    p.lastMeasureKey = null;
    renderMeasureTabs(+id, measureAvailability(h));
  }
  // The newly-shown plot was hidden (zero width) until now, so it must be re-fit.
  if (activeHost != null) fitPane(activeHost);
}

// One place that decides whether each measurement has anything to show, so the tab strip, the
// row body and the "why not" text can never disagree.
function measureAvailability(h) {
  // A rejected custom artifact has no trusted application/metric identity. Do not let the previous
  // reference application's descriptor make its empty charts look like valid selectable metrics.
  if (h.runner_adapter === "host-span-artifact" && h.manifest_status === "invalid") {
    const reason = h.manifest_error || "manifest validation failed";
    return Object.fromEntries(MEASURES.map(metric => [
      metric.key, `Artifact rejected — ${reason}`,
    ]));
  }
  // A tab is dimmed only when the measurement CANNOT exist on this machine/topology -- not when
  // it merely has no data yet. Keying this off "do we have samples" made every tab except
  // Critical Host Path used to look disabled whenever the app was stopped, which read as broken.
  const app = applicationById(h.application_id);
  const supported = new Set((app && app.metric_ids) || []);
  return Object.fromEntries(MEASURES.map(metric => [
    metric.key,
    app && !supported.has(metric.metricId)
      ? `${app.label} does not declare this metric.`
      : metric.availabilityField && h[metric.availabilityField] === false
      ? metric.unavailableReason : null,
  ]));
}

// Separate from availability: a measurement can be perfectly available and simply have no
// samples yet (app stopped, or the workload that produces it is switched off). That is an empty
// chart with an explanation, not a disabled tab.
function measureEmptyReason(h, key) {
  const metric = MEASURES.find(item => item.key === key);
  const st = h[`stats_${MEASURE_FIELD[key]}`] ||
    (metric && metric.metricId === "critical_compute" ? h.stats : {}) || {};
  if (st.p50 !== undefined && st.p50 !== null) return null;
  if (h.runner_adapter === "host-span-artifact") {
    const qualification = h.host_span_qualification || {};
    if (h.manifest_status === "invalid") {
      return `Artifact rejected — ${h.manifest_error || "manifest validation failed"}`;
    }
    if (qualification.status === "invalid") {
      return "No valid samples in this INVALID artifact; inspect its artifact status and outcomes above.";
    }
    if (h.artifact_finalized === true) {
      return "No valid samples for this metric in the finalized artifact; inspect invalid and dropped outcomes above.";
    }
    return "No finalized artifact yet — start the custom app with its approved command, then wait for completion.";
  }
  return metric ? metric.emptyReason : "No samples yet — start the app, or wait for the first frames.";
}
