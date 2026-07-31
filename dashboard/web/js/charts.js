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
// question a few minutes apart. Columns are the four spans; the metric shown across all of them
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
  const active = !!(run && run.active);
  const head =
    `<div class="exphead">` +
      `<b class="secttl">Registered Experiments</b>` +
      `<span class="qmeta">${rows.length ? `${rows.length} point${rows.length > 1 ? "s" : ""} · ` +
        `${rows.reduce((a, r) => a + (r.e.repeats || 1), 0)} run${
          rows.reduce((a, r) => a + (r.e.repeats || 1), 0) > 1 ? "s" : ""}` : ``}</span>` +
      `<span class="spacer"></span>` +
      (active
        ? `<button class="btn stop" onclick="benchRunAll('stop')">Stop</button>`
        : `<button class="btn start" ${rows.length ? "" : "disabled"} ` +
          `onclick="benchRunAll('run_all')" title="Runs every point below, on every device, in ` +
          `order, repeats included. Each is launched, allowed to settle, then sampled to its ` +
          `target.">Start Experiment</button>`) +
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
      return `<tr${locked ? ` class="reglocked"` : ``}>` +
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
      `<td class="lbl qmeta cfgcol" title="${esc(JSON.stringify(e.config || {}))}">` +
        `${esc(describeCfg(e.config || {}))}</td>` +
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
    bits.push(`sim ${c.sim_transport || "memory"}` +
              (c.sim_width ? ` ${c.sim_width}×${c.sim_height}` : ``));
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
    bits.push(`hsb ${c.transport || "auto"}`);
  }
  bits.push(c.kernel === "nbody" ? `nbody ${fmtK(c.bodies || 0)}`
          : c.kernel === "off" ? "no kernel" : "roi");
  // The AI antagonist, stated either way. "no AI" is not a default worth hiding -- it is half of
  // the comparison this lab exists to make, and a blank where it should be reads as "unknown".
  bits.push(c.load ? `${(c.ai_model || "AI").replace("DA3-", "")}@${c.ai_size}` : "no AI");

  // KNOBS SPELLED OUT, never "K1+K2".
  //
  // This column is now the only description of a point, and it is what gets read aloud, pasted
  // into a report and compared against a row someone else produced. "K1,K2" means nothing without
  // our spec, and these are the same words printed on the buttons that set them -- so a row can be
  // traced back to the control that produced it without a decoder ring. Matches describe() in
  // bench.py, deliberately: the two must not drift.
  //
  // Read from the BOOLEANS, not from the `knobs` string. Both are captured, but the string is the
  // launcher's wire format ("k1,k2") while the booleans are what the buttons set -- and a config
  // registered before the string existed still has the booleans.
  const knobs = [];
  if (c.rtos) knobs.push("RT Scheduler");
  if (c.pin) knobs.push("Pinned Cores");
  if (c.greenctx) knobs.push(c.critical_sms ? `Green Context ${c.critical_sms} SM` : "Green Context");
  bits.push(knobs.length ? knobs.join(" + ") : "no knobs");

  // Topology and the two viewers. Named only when ON: these are genuinely off in almost every
  // row, and a column that ends "· single process · no MPS · no viewers" every time buries the
  // three or four bits that actually differ between two points.
  if (c.distributed) bits.push("distributed");
  if (c.mps) bits.push("MPS");
  if (c.show_camera && c.show_depth) bits.push("camera + depth view");
  else if (c.show_camera) bits.push("camera view");
  else if (c.show_depth) bits.push("depth view");
  return bits.join(" · ");
}

// Editing a registered point. Only the three fields that do not change WHAT is measured; the
// server refuses while a run is active, because the driver expanded the queue into points when it
// started and an edit now would show in the table without changing what is being measured.
// Removing a registered point asks first. It is one click, it is next to two editable fields you
// might have been aiming for, and what it destroys took a deliberate act to create -- a
// configuration staged in the controls and captured. Undo would be better; a question is cheap.
function removeExp(hostId, expId, label) {
  if (!confirm(`Remove "${label}" from ${hostName(hostId)}'s queue?\n\n` +
               `Any measurements already taken for it are kept.`)) return;
  benchPost(hostId, {action: "unregister", id: expId});
}

function editExp(hostId, expId, field, value) {
  const body = {action: "update_exp", id: expId};
  body[field] = field === "label" ? value : (parseInt(value, 10) || 0);
  benchPost(hostId, body);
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
      rows.push({hid, res: r, rep: r.repeat,
                 // `seq` comes from the RESULT, not from the queue entry: an auto-labelled point
                 // whose queue entry has since been deleted must still be able to name itself.
                 exp: {id: r.experiment_id, label: r.label, seq: r.seq, repeats: r.repeats,
                       samples: r.samples_target, config: r.config},
                 orphan: !exp});
    }
  }
  // The point being measured right now has no result row yet, so it would vanish from the page
  // between starting and finishing. Show it, once, at the end.
  if (run && run.active && run.point) {
    const already = rows.some(r => r.hid === run.host_id && r.exp.label === run.point
                                   && r.rep === run.repeat);
    if (!already) {
      rows.push({hid: run.host_id, res: null, rep: run.repeat || 1, live: true,
                 exp: {id: -1, label: run.point, repeats: run.repeat || 1, samples: run.target,
                       config: {}}});
    }
  }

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
                              expStat]);
  if (el.dataset.key === key) return;
  el.dataset.key = key;

  if (!rows.length) {
    // Registered-but-not-yet-run is NOT a row here any more -- it is the section above. So this
    // says the one thing left to say: nothing has been measured.
    el.innerHTML = registeredTable(hosts, run) +
      `<div class="expcard"><div class="exphead"><b class="secttl">Results</b></div>` +
      `<p class="hint">No measurements yet. Press <b>Start Experiment</b> to start capture.</p>` +
      `</div>`;
    return;
  }

  const M = expStat;   // p50 | p99 | std | max, chosen by the selector above the table
  const cell = (r, span) => {
    if (!r.res) return `<td class="na">—</td>`;
    const s = (r.res.spans || {})[span];
    // "n/a" and "—" are different facts and the table must not blur them: n/a means this machine
    // cannot produce that span at all (no hardware timestamp on the webcam path), — means it has
    // simply not been measured yet.
    if (!s) return `<td class="na">n/a</td>`;
    return `<td>${s[M] != null ? s[M].toFixed(2) : "—"}</td>`;
  };
  const running = (r) => run && run.host_id === r.hid && run.point === r.exp.label
                         && run.repeat === r.rep;
  const statusOf = (r) => {
    // A row that aborted, fell short of its sample target, or was taken on an unlocked GPU is not
    // comparable with its neighbours, and that has to be visible where the numbers are rather than
    // in a footnote nobody reads once there is a table on screen.
    //
    // The rest of the provenance -- sample count, dropped frames, share over budget, when -- hangs
    // off the "done" pill as a tooltip instead of its own columns. Those numbers say whether the
    // row can be TRUSTED, which is a question you ask about one row at a time; the four spans are
    // what you compare DOWN a column, and giving both equal width would bury the comparison.
    if (r.res) {
      const g = (r.res.spans || {}).compute || {};
      const why =
        `n = ${g.n ?? 0} of ${r.res.samples_target ?? "?"} samples\n` +
        `dropped: ${r.res.gaps ?? 0} frames\n` +
        `over budget: ${r.res.deadline_miss_pct == null ? "n/a"
          : r.res.deadline_miss_pct + "% of " + (r.res.budget_ms ?? 16.67) + " ms"}\n` +
        `measured: ${r.res.at || "?"}`;
      return (r.res.aborted
                ? `<span class="rflag bad" title="${esc(r.res.aborted)}">ABORTED</span>`
                : `<span class="okpill" title="${esc(why)}">done</span>`) +
        (r.res.short && !r.res.aborted
          ? `<span class="rflag" title="The capture stopped before reaching its sample target — ` +
            `usually the pipeline dropping frames because it is over budget.">SHORT</span>` : ``) +
        (r.res.clocks && r.res.clocks.locked === false
          ? `<span class="rflag" title="GPU clocks were NOT locked for this run, so it is not ` +
            `comparable with a locked one — the governor was free to move underneath it.">` +
            `UNLOCKED</span>` : ``);
    }
    if (running(r)) return `<span class="qmeta">${esc(run.phase)}…</span>`;
    return `<span class="qmeta">queued</span>`;
  };

  const total = run ? run.total : 0;
  const doneFrac = run
    ? Math.min(1, (run.index + (run.target ? run.captured / run.target : 0)) / Math.max(1, total))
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
        <a class="rtab" href="/benchmark/export?fmt=csv" download>Export CSV</a>
        <a class="rtab" href="/benchmark/export?fmt=json" download>Export JSON</a>
        ${run ? `` : `<button class="rtab" onclick="clearAllResults()">Clear results</button>`}
        <span class="spacer"></span>
        <span class="expmeasure">show
          ${["p50", "p99", "std", "max"].map(m =>
            `<button class="mbtn${m === M ? " on" : ""}" onclick="setExpStat('${m}')">${m}</button>`).join("")}
        </span>
      </div>
      ${run ? `<div class="bprog"><span class="phase">${run.phase}</span>
          <span>${run.point ? esc(run.point) : ""}</span>
          ${run.total ? `<span class="qmeta">point ${Math.min(run.index + 1, run.total)}/${run.total}${run.repeat ? ` · repeat ${run.repeat}` : ""}${run.phase === "capturing" ? ` · ${run.captured}/${run.target} samples` : ""}</span>` : ""}
          <span class="bbar"><i style="width:${(doneFrac * 100).toFixed(1)}%"></i></span>
          ${run.message ? `<span class="qmeta">${esc(run.message)}</span>` : ""}</div>` : ""}
      <div class="rwrap"><table class="res"><thead><tr>
        <th title="Hover a row's label for the full configuration it ran with.">Label</th>
        <th>Device</th><th>Rep</th>
        <th title="sensor readout + transport; unavailable on webcam hosts">Photon→Memory<br><span class="unit">${M} ms</span></th>
        <th title="CSI unpack + demosaic">Frame Prep<br><span class="unit">${M} ms</span></th>
        <th title="the application kernel">Critical Compute<br><span class="unit">${M} ms</span></th>
        <th title="Depth Anything, end to end">AI Workload<br><span class="unit">${M} ms</span></th>
        <th>Status</th>
      </tr></thead><tbody>` +
      rows.map(r =>
        `<tr${running(r) ? ` class="rrun"` : ``}>` +
        // JUST THE LABEL, with the configuration on hover. It used to print the full config
        // inline, which on a row carrying ingest, kernel, AI, knobs and topology ran wider than
        // the four span columns put together and pushed the numbers -- the thing you came to
        // compare -- off the right of the table.
        //
        // The tooltip is the READABLE summary, the same sentence the Registered table shows, not
        // the raw JSON that used to be here. A row whose experiment has been unregistered still
        // gets one, because the config travels with the result.
        `<td class="lbl" title="${esc(describeCfg((r.res || r.exp).config || {}))}">` +
        `${esc(expLabel(r.hid, r.exp.label, r.exp.seq))}</td>` +
        `<td class="lbl">${esc(hostName(r.hid))}</td>` +
        `<td class="na">${r.rep}/${r.exp.repeats}</td>` +
        cell(r, "transport") + cell(r, "prep") + cell(r, "compute") + cell(r, "ai") +
        `<td>${statusOf(r)}</td>` +
        `</tr>`).join("") +
      `</tbody></table></div>
    </div>`;
}

// Start every device's queue, or stop whatever is running. The driver runs one host at a time --
// two machines measuring at once would contend for nothing shared, but the operator's attention
// is shared, and a sequential run is the one whose progress bar means something.
function benchRunAll(action) {
  fetch("/benchmark", {method: "POST", headers: {"Content-Type": "application/json"},
                       body: JSON.stringify({action})}).catch(() => {});
}

// Results are also written to results/benchmarks/ on this machine, so clearing here loses the
// table, not the measurements — but a table someone spent bench minutes on still deserves the ask.
function clearAllResults() {
  if (confirm("Delete all benchmark results, on every device?")) benchRunAll("clear_results_all");
}

// Which STATISTIC the experiments table shows, across all four span columns at once.
//
// The spans are the columns, so the only choice left is p50 / p99 / std / max -- and it is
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
    `<span class="tname" id="tab-name-${hostId}">${hostName(hostId)}</span>`;
  t.onclick = () => setActive(hostId);
  document.getElementById("tabs").appendChild(t);
  tabs[hostId] = t;
}

// Resize both plots to their live container width and repaint both hists. uPlot needs an
// explicit pixel width (it won't follow the container), and the hist canvas only recomputes
// its backing size when drawn — so both must be re-fit on tab-switch and on window resize.
// Only the visible pane has non-zero container widths, so we only fit the active host.
function fitPane(hostId) {
  const p = panes[hostId], h = last[hostId];
  if (!p) return;
  for (const [key, plot] of [["t", p.plotT], ["c", p.plotC], ["p", p.plotP], ["a", p.plotA]]) {
    const cont = document.getElementById(`chart-${key}-${hostId}`);
    if (cont && cont.clientWidth > 0) plot.setSize({width: cont.clientWidth, height: plot.height});
  }
  if (h) {
    drawHist(p.histT, h.chart_transport || [], (h.stats_transport || {}).p99 || 0, "#d29922");
    drawHist(p.histC, h.chart_compute || [], (h.stats_compute || {}).p99 || 0, "#58a6ff");
    drawHist(p.histP, h.chart_prep || [], (h.stats_prep || {}).p99 || 0, "#3fb950");
    drawHist(p.histA, h.chart_ai || [], (h.stats_ai || {}).p99 || 0, "#f85149");
  }
}

// Render the measurement tab strip for a host. `avail` maps key -> null when available, or a
// reason string when not, so an unavailable measurement is dimmed rather than hidden -- the user
// can still click it and read why.
function renderMeasureTabs(hostId, avail) {
  const bar = document.getElementById(`mtabs-${hostId}`);
  if (!bar) return;
  // Rebuild ONLY when the strip's content would actually change.
  //
  // This used to run on every stream tick, replacing the buttons several times a second. A mouse
  // click only fires when mousedown and mouseup land on the SAME element, so the buttons were
  // being destroyed between the two and the click event never completed -- the tabs were
  // unclickable by mouse while keyboard activation (Enter on a focused button) still worked,
  // because that is instantaneous. It also stole focus back to the first tab on every rebuild,
  // which looked like the page flashing.
  const key = activeMeasure + "|" + MEASURES.map(m => avail[m.key] ? "0" : "1").join("");
  const p = panes[hostId];
  if (p && p.lastMeasureKey === key) { applyMeasure(hostId); return; }
  if (p) p.lastMeasureKey = key;
  bar.innerHTML = MEASURES.map(m => {
    const off = avail[m.key] ? " dim" : "";
    const on = m.key === activeMeasure ? " on" : "";
    return `<button class="mtab mt-${m.key}${on}${off}" onclick="setMeasure('${m.key}')" ` +
           `title="${off ? avail[m.key].replace(/"/g, "&quot;") : m.label}">` +
           `<span class="mdot"></span>${m.label}</button>`;
  }).join("");
  applyMeasure(hostId);
}

function applyMeasure(hostId) {
  const p = panes[hostId];
  if (!p) return;
  let becameVisible = false;
  for (const m of MEASURES) {
    const row = p.el.querySelector(`#mrow-${m.key}-${hostId}`);
    if (!row) continue;
    const want = m.key === activeMeasure;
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

function setMeasure(key) {
  activeMeasure = key;
  for (const id in panes) {
    applyMeasure(+id);
    const h = last[id];
    if (h) renderMeasureTabs(+id, measureAvailability(h));
  }
  // The newly-shown plot was hidden (zero width) until now, so it must be re-fit.
  if (activeHost != null) fitPane(activeHost);
}

// One place that decides whether each measurement has anything to show, so the tab strip, the
// row body and the "why not" text can never disagree.
function measureAvailability(h) {
  // A tab is dimmed only when the measurement CANNOT exist on this machine/topology -- not when
  // it merely has no data yet. Keying this off "do we have samples" made every tab except
  // Critical Compute look disabled whenever the app was stopped, which read as broken.
  const has = (k) => ((h[`stats_${k}`] || {}).p50 !== undefined &&
                      (h[`stats_${k}`] || {}).p50 !== null);
  return {
    c: null,
    p: null,   // every current build stamps the prep boundary
    t: h.transport_available ? null
       : "Photon→memory latency is unavailable on this machine — the USB webcam path has no " +
         "FPGA/PTP timestamp for the photon-to-receive interval. Only the HSB machines expose " +
         "it — via RoCE or UDP sockets alike, since the stamp comes from the FPGA, not the " +
         "transport.",
    a: h.ai_available === false
       ? "The AI workload cannot be measured in this configuration."
       : null,
  };
}

// Separate from availability: a measurement can be perfectly available and simply have no
// samples yet (app stopped, or the workload that produces it is switched off). That is an empty
// chart with an explanation, not a disabled tab.
function measureEmptyReason(h, key) {
  const st = h[`stats_${MEASURE_FIELD[key]}`] || {};
  if (st.p50 !== undefined && st.p50 !== null) return null;
  if (key === "a") {
    return "No Depth Anything samples yet — pick a model in AI Workload (it is OFF), or wait " +
           "for the first frames.";
  }
  return "No samples yet — start the app, or wait for the first frames.";
}
