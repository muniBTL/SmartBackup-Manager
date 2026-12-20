// Compare two folders: a source (master copy) against a destination. Read-only on both sides.
// Choose the folders, press "Compare now", watch progress, then read the summary, the
// folder-by-folder breakdown and every file's result; the full report can be saved as CSV + text.
import { toast, go } from "../app.js";
import { get, post, listen } from "../api.js";
import { esc, bytes, count, plural, duration, icon, badge, debounce } from "../util.js";
import { chooseFolder } from "./pickers.js";

const SAVED = "sbm-compare";
const PAGE = 200;

const FILE_STATUS = {
  identical: ["success", "Identical"],
  different: ["warning", "Different"],
  missing: ["error", "Missing in destination"],
  extra: ["info", "Extra in destination"],
  type_mismatch: ["error", "File / folder clash"],
  error: ["error", "Could not read"],
  skipped: ["", "Skipped (cloud-only)"],
};
const FOLDER_STATUS = {
  identical: ["success", "Identical"],
  different: ["warning", "Has differences"],
  missing: ["error", "Missing in destination"],
  extra: ["info", "Only in destination"],
};
const FILE_FILTERS = [
  ["problems", "Needs attention"], ["different", "Different"], ["missing", "Missing"], ["extra", "Extra"],
  ["type_mismatch,error,skipped", "Other"], ["identical", "Identical"], ["", "All"],
];

const statusBadge = (map, s) => { const [k, t] = map[s] || ["", s]; return badge(k, t); };
const folderName = (p) => (p ? p : "(top folder)");

export function mount(root) {
  const saved = (() => { try { return JSON.parse(localStorage.getItem(SAVED) || "{}"); } catch (_) { return {}; } })();
  const ui = {
    source: saved.source || "", destination: saved.destination || "",
    mode: saved.mode || "full", ignore_system: saved.ignore_system !== false,
    running: false, progress: null, summary: null,
    fileFilter: "problems", fileQuery: "", folderFilter: null, fileRows: [], fileTotal: 0,
    folderFilterStatus: "problems", folderQuery: "", folderRows: [], folderTotal: 0,
  };
  const remember = () => localStorage.setItem(SAVED, JSON.stringify(
    { source: ui.source, destination: ui.destination, mode: ui.mode, ignore_system: ui.ignore_system }));

  root.innerHTML = `<div class="page" id="cmp">
    <header class="page-head">
      <div class="stack-sm"><h1>Compare two folders</h1>
        <p class="muted small">Check that a copy matches its master. Every folder and file is compared; nothing is changed in either folder.</p></div>
      <div class="row wrap"><button class="btn ghost" id="cmp-back">${icon("arrow_back", "sm")}Dashboard</button></div>
    </header>

    <section class="block" aria-labelledby="cmp-pick-h">
      <h2 id="cmp-pick-h">Folders to compare</h2>
      <article class="card">
        <div class="job-flow cmp-flow">
          <div class="endpoint cmp-end"><div class="tile-icon">${icon("folder", "lg")}</div>
            <div class="stack-sm grow"><label class="label" for="cmp-src">Source — master copy (first folder)</label>
              <input class="input mono" id="cmp-src" placeholder="/Users/you/Photos  or  C:\\Users\\you\\Photos" value="${esc(ui.source)}">
              <div class="row"><button class="btn secondary small" id="cmp-src-pick">${icon("folder_open", "sm")}Browse…</button></div></div></div>
          <div class="flow-arrow"><button class="btn icon-only" id="cmp-swap" title="Swap source and destination" aria-label="Swap source and destination">${icon("sync")}</button></div>
          <div class="endpoint cmp-end"><div class="tile-icon">${icon("folder_open", "lg")}</div>
            <div class="stack-sm grow"><label class="label" for="cmp-dst">Destination — copy to check (second folder)</label>
              <input class="input mono" id="cmp-dst" placeholder="/Volumes/Drive/Photos  or  E:\\Photos" value="${esc(ui.destination)}">
              <div class="row"><button class="btn secondary small" id="cmp-dst-pick">${icon("folder_open", "sm")}Browse…</button></div></div></div>
        </div>
        <div class="cmp-options">
          <fieldset class="stack-sm cmp-fieldset"><legend class="label">How to compare files</legend>
            <label class="radio-card"><input type="radio" name="cmp-mode" value="full" ${ui.mode === "full" ? "checked" : ""}>
              <div class="stack-sm" style="gap:2px"><strong>Thorough — compare contents</strong><span class="small muted">Reads every file of the same size on both sides and compares fingerprints (SHA-256). Proves the copies match; takes as long as reading both folders.</span></div></label>
            <label class="radio-card"><input type="radio" name="cmp-mode" value="quick" ${ui.mode === "quick" ? "checked" : ""}>
              <div class="stack-sm" style="gap:2px"><strong>Quick — size and modified date</strong><span class="small muted">Fast. Files with the same size and date (within 2 seconds) count as identical; contents are not read.</span></div></label>
          </fieldset>
          <label class="row small"><input type="checkbox" class="check" id="cmp-ignore" ${ui.ignore_system ? "checked" : ""}>
            Ignore system files (.DS_Store, ._ files, Thumbs.db, desktop.ini…)</label>
        </div>
        <div class="spread">
          <span class="small muted" id="cmp-hint"></span>
          <div class="row"><button class="btn primary" id="cmp-run">${icon("search", "sm")}Compare now</button></div>
        </div>
      </article>
    </section>

    <section class="block hidden" id="cmp-progress" aria-live="polite"></section>
    <section class="block hidden" id="cmp-results"></section>
  </div>`;

  const $ = (sel) => root.querySelector(sel);
  const srcIn = $("#cmp-src"), dstIn = $("#cmp-dst");

  // ------------------------------------------------------------ inputs
  const syncInputs = () => {
    ui.source = srcIn.value.trim(); ui.destination = dstIn.value.trim();
    remember(); renderControls();
  };
  srcIn.oninput = syncInputs; dstIn.oninput = syncInputs;
  srcIn.onkeydown = dstIn.onkeydown = (e) => { if (e.key === "Enter") start(); };
  $("#cmp-back").onclick = () => go("#/dashboard");
  $("#cmp-src-pick").onclick = async () => {
    const p = await chooseFolder("Choose the source folder (master copy)", ui.source);
    if (p) { srcIn.value = p; syncInputs(); }
  };
  $("#cmp-dst-pick").onclick = async () => {
    const p = await chooseFolder("Choose the destination folder (copy to check)", ui.destination);
    if (p) { dstIn.value = p; syncInputs(); }
  };
  $("#cmp-swap").onclick = () => { [srcIn.value, dstIn.value] = [dstIn.value, srcIn.value]; syncInputs(); };
  root.querySelectorAll("input[name=cmp-mode]").forEach(r => (r.onchange = () => { ui.mode = r.value; remember(); }));
  $("#cmp-ignore").onchange = (e) => { ui.ignore_system = e.target.checked; remember(); };
  $("#cmp-run").onclick = () => start();

  function renderControls() {
    const ready = ui.source && ui.destination;
    $("#cmp-run").disabled = !ready || ui.running;
    $("#cmp-hint").textContent = ui.running ? "A comparison is running."
      : !ready ? "Choose both folders to compare."
      : ui.source === ui.destination ? "Choose two different folders." : "";
    for (const id of ["#cmp-src", "#cmp-dst", "#cmp-src-pick", "#cmp-dst-pick", "#cmp-swap"]) $(id).disabled = ui.running;
  }

  // ------------------------------------------------------------ run
  async function start() {
    if (ui.running) return;
    syncInputs();
    if (!ui.source || !ui.destination) return toast("Choose both a source and a destination folder.", "warning");
    ui.running = true; ui.progress = { phase: "scan_source", scanned: 0 }; ui.startedAt = Date.now();
    renderControls(); renderProgress();
    $("#cmp-results").classList.add("hidden");  // before the request: a tiny comparison can finish first
    try {
      await post("/api/compare", { source: ui.source, destination: ui.destination, mode: ui.mode, ignore_system: ui.ignore_system });
    } catch (e) {
      ui.running = false; renderControls(); renderProgress();
      if (ui.summary) $("#cmp-results").classList.remove("hidden");
      toast(e.message, "error");
    }
  }

  async function stop() {
    try { await post("/api/compare/cancel"); toast("Stopping the comparison…"); }
    catch (e) { toast(e.message, "error"); }
  }

  function renderProgress() {
    const el = $("#cmp-progress");
    if (!ui.running) { el.classList.add("hidden"); el.innerHTML = ""; return; }
    const p = ui.progress || {};
    const phases = { scan_source: "Listing the source folder", scan_destination: "Listing the destination folder",
                     contents: "Comparing file contents" };
    const pct = p.phase === "contents" && p.bytes_total ? Math.round((100 * p.bytes_done) / p.bytes_total)
      : p.phase === "contents" && !p.bytes_total ? 100 : null;
    const detail = p.phase === "contents"
      ? `${count(p.files_done || 0)} of ${plural(p.files_total || 0, "file")} · ${bytes(p.bytes_done || 0)} of ${bytes(p.bytes_total || 0)} read`
      : `${count(p.scanned || 0)} items found`;
    el.classList.remove("hidden");
    el.innerHTML = `<h2>Comparing…</h2><article class="card">
      <div class="spread"><div class="row"><div class="tile-icon sm info">${icon("search")}</div>
        <div class="stack-sm" style="gap:0"><strong>${esc(phases[p.phase] || "Working")}</strong><span class="small muted mono">${esc(detail)}</span></div></div>
        <div class="row"><span class="mono muted small">${esc(duration((Date.now() - (ui.startedAt || Date.now())) / 1000))}</span>
          <button class="btn danger small" id="cmp-stop">${icon("stop", "sm")}Stop</button></div></div>
      <div class="progress ${pct === null ? "indeterminate" : ""}"><div style="width:${pct ?? 30}%"></div></div>
      ${p.file ? `<div class="small muted mono truncate" title="${esc(p.file)}">${esc(p.file)}</div>` : ""}
    </article>`;
    $("#cmp-stop").onclick = stop;
  }

  // ------------------------------------------------------------ results
  async function showResults(summary) {
    ui.summary = summary;
    ui.fileFilter = "problems"; ui.folderFilter = null; ui.fileQuery = "";
    ui.folderFilterStatus = "problems"; ui.folderQuery = "";
    const el = $("#cmp-results");
    if (!summary) { el.classList.add("hidden"); return; }
    el.classList.remove("hidden");
    if (!summary.counts) {  // failed before anything was compared
      el.innerHTML = `<h2>Result</h2><div class="banner error">${icon("error")}<div class="grow"><strong>The comparison failed.</strong> ${esc(summary.message || "")}</div></div>`;
      return;
    }
    const s = summary, c = s.counts, fc = s.folder_counts;
    const verdict = {
      identical: ["success", "check_circle", "The folders are identical.", `The destination is an exact copy of the source: every one of ${plural(s.source_totals.files, "file")} and ${plural(s.source_totals.folders, "folder")} matches.`],
      complete_with_extras: ["info", "info", "Everything in the source is in the destination.", `All ${plural(s.source_totals.files, "source file")} match. The destination also has ${plural(c.extra, "extra file")}${fc.extra ? ` and ${plural(fc.extra, "extra folder")}` : ""} that the source does not.`],
      differences: ["warning", "warning", "The destination does not match the source.", verdictDetail(s)],
      incomplete: ["error", "error", s.status === "cancelled" ? "The comparison was stopped." : "The comparison did not finish.", s.message || ""],
    }[s.verdict];
    const method = s.mode === "full" ? "Contents (SHA-256)" : "Size and modified date";
    el.innerHTML = `
      <div class="spread"><h2>Result</h2>
        <div class="row wrap"><button class="btn secondary" id="cmp-export">${icon("description", "sm")}Save full report</button>
          <button class="btn secondary" id="cmp-again">${icon("refresh", "sm")}Compare again</button></div></div>
      <div class="banner ${verdict[0]} cmp-verdict">${icon(verdict[1])}<div class="grow"><strong>${esc(verdict[2])}</strong> ${esc(verdict[3])}</div></div>
      <article class="card tight">
        <dl class="kv cmp-kv">
          <dt>Source (master)</dt><dd class="mono truncate" title="${esc(s.source)}">${esc(s.source)}</dd>
          <dt>Destination</dt><dd class="mono truncate" title="${esc(s.destination)}">${esc(s.destination)}</dd>
          <dt>Method</dt><dd>${esc(method)}${s.ignore_system ? " · system files ignored" : ""}</dd>
          <dt>Finished</dt><dd class="mono">${esc(new Date(s.finished_at).toLocaleString())} · ${esc(duration(s.seconds))}</dd>
        </dl>
      </article>
      <section class="stats" aria-label="Files summary">
        ${stat("Identical", c.identical, `${s.match_percent}% of source files`, "success")}
        ${stat("Different", c.different, c.different ? [bytes(s.bytes.different), s.different_newer.source ? `${count(s.different_newer.source)} newer in source` : "", s.different_newer.destination ? `${count(s.different_newer.destination)} newer in destination` : ""].filter(Boolean).join(" · ") : "none", c.different ? "warning" : "")}
        ${stat("Missing in destination", c.missing, c.missing ? bytes(s.bytes.missing) : "none", c.missing ? "error" : "")}
        ${stat("Extra in destination", c.extra, c.extra ? bytes(s.bytes.extra) : "none", c.extra ? "info" : "")}
      </section>
      <section class="stats" aria-label="Totals">
        ${stat("Source", s.source_totals.files, `files · ${count(s.source_totals.folders)} folders · ${bytes(s.source_totals.bytes)}`)}
        ${stat("Destination", s.destination_totals.files, `files · ${count(s.destination_totals.folders)} folders · ${bytes(s.destination_totals.bytes)}`)}
        ${stat("Folders", s.folders_total, `${count(fc.identical)} identical · ${count(fc.different)} with differences · ${count(fc.missing)} missing · ${count(fc.extra)} extra`, fc.different || fc.missing ? "warning" : "")}
        ${stat("Other", c.type_mismatch + c.error + c.skipped, `${count(c.type_mismatch)} file/folder clash · ${count(c.error)} unreadable · ${count(c.skipped)} cloud-only`, c.type_mismatch || c.error ? "error" : "")}
      </section>

      <section class="block" aria-labelledby="cmp-folders-h">
        <div class="spread"><div class="row"><h2 id="cmp-folders-h">Folder by folder</h2><span class="mono muted small" id="cmp-folders-count"></span></div>
          <div class="row wrap">
            <input class="input cmp-search" id="cmp-folder-q" placeholder="Filter folders…" aria-label="Filter folders">
            <div class="segmented" role="tablist" aria-label="Which folders">
              <button role="tab" data-ffs="problems" aria-selected="true">With differences</button><button role="tab" data-ffs="" aria-selected="false">All folders</button></div></div></div>
        <p class="small muted">File counts include every file below the folder, at any depth. Click a folder to see its files.</p>
        <article class="card tight" id="cmp-folders"></article>
      </section>

      <section class="block" aria-labelledby="cmp-files-h">
        <div class="spread"><div class="row"><h2 id="cmp-files-h">Files</h2><span class="mono muted small" id="cmp-files-count"></span></div>
          <input class="input cmp-search" id="cmp-file-q" placeholder="Filter by name or path…" aria-label="Filter files"></div>
        <div class="row wrap" id="cmp-file-tabs"></div>
        <div id="cmp-folder-chip"></div>
        <article class="card tight" id="cmp-files"></article>
      </section>`;
    $("#cmp-export").onclick = exportReport;
    $("#cmp-again").onclick = () => start();
    el.querySelectorAll("[data-ffs]").forEach(b => (b.onclick = () => {
      ui.folderFilterStatus = b.dataset.ffs;
      el.querySelectorAll("[data-ffs]").forEach(x => x.setAttribute("aria-selected", x === b));
      loadFolders();
    }));
    $("#cmp-folder-q").oninput = debounce((e) => { ui.folderQuery = e.target.value; loadFolders(); }, 200);
    $("#cmp-file-q").oninput = debounce((e) => { ui.fileQuery = e.target.value; loadFiles(); }, 200);
    renderFileTabs();
    await Promise.all([loadFolders(), loadFiles()]);
  }

  function verdictDetail(s) {
    const c = s.counts, parts = [];
    if (c.missing) parts.push(`${plural(c.missing, "file")} missing`);
    if (s.folder_counts.missing) parts.push(`${plural(s.folder_counts.missing, "folder")} missing`);
    if (c.different) parts.push(`${plural(c.different, "file")} different`);
    if (c.type_mismatch) parts.push(`${count(c.type_mismatch)} file/folder clash${c.type_mismatch === 1 ? "" : "es"}`);
    if (c.error) parts.push(`${plural(c.error, "item")} could not be read`);
    if (c.extra) parts.push(`${plural(c.extra, "extra file")} in the destination`);
    return parts.join(", ") + ". See the details below.";
  }

  function stat(label, value, sub, tone = "") {
    const color = { success: "var(--success)", warning: "var(--warning)", error: "var(--error)", info: "var(--info)" }[tone];
    return `<div class="stat-card"><span class="label">${esc(label)}</span>
      <span class="mono-lg cmp-big" ${color ? `style="color:${color}"` : ""}>${count(value)}</span>
      <span class="small muted">${esc(sub)}</span></div>`;
  }

  function renderFileTabs() {
    const c = ui.summary.counts;
    const n = (f) => f === "" ? ui.summary.items_total
      : f === "problems" ? c.different + c.missing + c.extra + c.type_mismatch + c.error
      : f.split(",").reduce((a, k) => a + (c[k] || 0), 0);
    $("#cmp-file-tabs").innerHTML = `<div class="segmented" role="tablist" aria-label="Which files">${FILE_FILTERS.map(([f, label]) =>
      `<button role="tab" data-fs="${f}" aria-selected="${ui.fileFilter === f}">${esc(label)} <span class="mono">${count(n(f))}</span></button>`).join("")}</div>`;
    root.querySelectorAll("[data-fs]").forEach(b => (b.onclick = () => { ui.fileFilter = b.dataset.fs; renderFileTabs(); loadFiles(); }));
    $("#cmp-folder-chip").innerHTML = ui.folderFilter !== null
      ? `<button class="chip" id="cmp-clear-folder">${icon("folder", "sm")}In ${esc(folderName(ui.folderFilter))} ${icon("close", "sm")}</button>` : "";
    const clear = $("#cmp-clear-folder");
    if (clear) clear.onclick = () => { ui.folderFilter = null; renderFileTabs(); loadFiles(); };
  }

  const query = (status, q, extra = {}) => {
    const p = new URLSearchParams({ status, q, ...extra });
    return p.toString();
  };

  async function loadFolders(more = false) {
    const el = $("#cmp-folders");
    if (!el) return;
    const offset = more ? ui.folderRows.length : 0;
    let r;
    try { r = await get(`/api/compare/folders?${query(ui.folderFilterStatus, ui.folderQuery, { offset, limit: PAGE })}`); }
    catch (e) { el.innerHTML = `<div class="banner warning">${icon("warning")}<div class="grow">${esc(e.message)}</div></div>`; return; }
    ui.folderRows = more ? ui.folderRows.concat(r.rows) : r.rows; ui.folderTotal = r.total;
    $("#cmp-folders-count").textContent = `${count(r.total)} ${r.total === 1 ? "folder" : "folders"}`;
    if (!ui.folderRows.length) {
      el.innerHTML = `<div class="empty">${icon(ui.folderFilterStatus ? "check_circle" : "folder", "lg")}<p>${ui.folderFilterStatus ? "Every folder matches." : "No folders."}</p></div>`;
      return;
    }
    el.innerHTML = `<div class="table-wrap"><table>
      <thead><tr><th>Folder</th><th>Status</th><th class="r">Files</th><th class="r">Identical</th><th class="r">Different</th><th class="r">Missing</th><th class="r">Extra</th><th class="r">Other</th><th class="r">Source size</th><th class="r">Dest. size</th></tr></thead>
      <tbody>${ui.folderRows.map((f, i) => `<tr class="clickable" data-i="${i}" tabindex="0" title="Show this folder's files">
        <td class="mono cmp-path"><span class="row" style="gap:6px">${icon(f.presence === "both" ? "folder" : "folder_off", "sm")}<span class="truncate" title="${esc(folderName(f.path))}">${esc(folderName(f.path))}</span></span></td>
        <td>${statusBadge(FOLDER_STATUS, f.status)}</td>
        <td class="r mono">${count(f.files)}</td>
        <td class="r mono muted">${count(f.identical)}</td>
        ${cell(f.different, "warning")}${cell(f.missing, "error")}${cell(f.extra, "info")}${cell(f.type_mismatch + f.error + f.skipped, "error")}
        <td class="r mono muted">${bytes(f.src_bytes)}</td><td class="r mono muted">${bytes(f.dst_bytes)}</td></tr>`).join("")}
      </tbody></table></div>
      ${ui.folderRows.length < r.total ? `<div class="row"><button class="btn ghost small" id="cmp-folders-more">${icon("add", "sm")}Show more (${count(r.total - ui.folderRows.length)} left)</button></div>` : ""}`;
    el.querySelectorAll("tr[data-i]").forEach(tr => {
      const open = () => {
        ui.folderFilter = ui.folderRows[Number(tr.dataset.i)].path;
        ui.fileFilter = "";
        renderFileTabs(); loadFiles();
        $("#cmp-files-h").scrollIntoView({ behavior: "smooth", block: "start" });
      };
      tr.onclick = open;
      tr.onkeydown = (e) => { if (e.key === "Enter") open(); };
    });
    const moreBtn = $("#cmp-folders-more");
    if (moreBtn) moreBtn.onclick = () => loadFolders(true);
  }

  const cell = (n, tone) => `<td class="r mono" style="color:${n ? `var(--${tone})` : "var(--text-2)"}">${count(n)}</td>`;

  const sideInfo = (size, mtime) => size === null || size === undefined ? `<span class="muted">—</span>`
    : `${bytes(size)}<br><span class="muted">${mtime ? esc(new Date(mtime).toLocaleString(undefined, { day: "numeric", month: "short", year: "numeric", hour: "2-digit", minute: "2-digit" })) : ""}</span>`;

  async function loadFiles(more = false) {
    const el = $("#cmp-files");
    if (!el) return;
    const offset = more ? ui.fileRows.length : 0;
    const extra = { offset, limit: PAGE };
    if (ui.folderFilter !== null) extra.folder = ui.folderFilter;
    let r;
    try { r = await get(`/api/compare/files?${query(ui.fileFilter, ui.fileQuery, extra)}`); }
    catch (e) { el.innerHTML = `<div class="banner warning">${icon("warning")}<div class="grow">${esc(e.message)}</div></div>`; return; }
    ui.fileRows = more ? ui.fileRows.concat(r.rows) : r.rows; ui.fileTotal = r.total;
    $("#cmp-files-count").textContent = `${count(r.total)} shown by this filter`;
    if (!ui.fileRows.length) {
      const good = ui.fileFilter === "problems" && !ui.fileQuery;
      el.innerHTML = `<div class="empty">${icon(good ? "check_circle" : "search", "lg")}<p>${good ? "Nothing needs attention here." : "No files match this filter."}</p></div>`;
      return;
    }
    el.innerHTML = `<div class="table-wrap"><table class="cmp-files">
      <thead><tr><th>File</th><th>Status</th><th>Details</th><th class="r">Source</th><th class="r">Destination</th></tr></thead>
      <tbody>${ui.fileRows.map(f => `<tr>
        <td class="mono cmp-path"><span class="truncate" title="${esc(f.path)}">${esc(f.path)}</span></td>
        <td>${statusBadge(FILE_STATUS, f.status)}</td>
        <td class="small">${esc(f.reason)}${f.newer ? `<br><span class="muted">Newer in the ${esc(f.newer)}</span>` : ""}</td>
        <td class="r mono small nowrap">${sideInfo(f.src_size, f.src_mtime)}</td>
        <td class="r mono small nowrap">${sideInfo(f.dst_size, f.dst_mtime)}</td></tr>`).join("")}
      </tbody></table></div>
      ${ui.fileRows.length < r.total ? `<div class="row"><button class="btn ghost small" id="cmp-files-more">${icon("add", "sm")}Show more (${count(r.total - ui.fileRows.length)} left)</button></div>` : ""}`;
    const moreBtn = $("#cmp-files-more");
    if (moreBtn) moreBtn.onclick = () => loadFiles(true);
  }

  async function exportReport() {
    try {
      const r = await post("/api/compare/export");
      toast(`Report saved in ${r.folder}: a summary (.txt) and every file's result (.csv).`, "success");
    } catch (e) { toast(e.message, "error"); }
  }

  // ------------------------------------------------------------ live updates
  const finish = async () => {
    if (!ui.running) return;
    ui.running = false; ui.progress = null;
    renderControls(); renderProgress();
    let st;
    try { st = await get("/api/compare"); } catch (e) { return toast(e.message, "error"); }
    if (st.running) { ui.running = true; renderControls(); renderProgress(); return; }
    const s = st.summary;
    if (s) toast(s.status !== "completed" ? (s.status === "cancelled" ? "Comparison stopped." : `Comparison failed: ${s.message || ""}`)
      : s.verdict === "identical" ? "The folders are identical." : s.verdict === "complete_with_extras" ? "Everything in the source is in the destination."
      : "Differences found. See the details.", s.status === "completed" && s.verdict !== "differences" ? "success" : "warning");
    await showResults(s);
  };

  const stopListening = listen((ev) => {
    if (ev.job !== "compare") return;
    if (ev.type === "compare") {
      if (!ui.running) { ui.running = true; ui.startedAt = ui.startedAt || Date.now(); renderControls(); }
      ui.progress = { ...(ui.progress && ui.progress.phase === ev.phase ? ui.progress : {}), ...ev };
      renderProgress();
    } else if (ev.type === "compare_done") {
      finish();
    }
  });
  // Safety net: if the event stream drops the final message, the status call still ends the wait.
  const poll = setInterval(async () => {
    if (!ui.running || document.visibilityState !== "visible") return;
    try { const st = await get("/api/compare"); if (!st.running) finish(); else renderProgress(); } catch (_) { /* keep waiting */ }
  }, 2000);

  // On open: show a comparison still running, or the last result.
  (async () => {
    renderControls();
    try {
      const st = await get("/api/compare");
      if (st.running) {
        ui.running = true; ui.startedAt = st.job && st.job.started_at ? new Date(st.job.started_at).getTime() : Date.now();
        ui.progress = ui.progress || { phase: "scan_source", scanned: 0 };
        renderControls(); renderProgress();
      } else if (st.summary) {
        if (!ui.source && !ui.destination && st.summary.source) {  // show which folders the result is for
          srcIn.value = st.summary.source; dstIn.value = st.summary.destination; syncInputs();
        }
        await showResults(st.summary);
      }
    } catch (e) { toast(e.message, "error"); }
  })();

  return () => { stopListening(); clearInterval(poll); };
}
