// Dashboard: job card, live transfer, drive storage, folder breakdown, summary strip.
import { store, on, backupNow, startVerify, stopJob, jobRunning, modal, toast, refresh, openHelp, exitApp } from "../app.js";
import { get, post } from "../api.js";
import { esc, bytes, count, plural, ago, date, duration, icon, badge, runBadge } from "../util.js";
import { openLog } from "./history.js";

const SERIES = ["--s1", "--s2", "--s3", "--s4", "--s5", "--s6"];

export function mount(root) {
  root.innerHTML = `<div class="page" id="dash">
    <header class="page-head" id="dash-head"></header>
    <div id="dash-banners" class="stack-sm"></div>
    <section class="block" aria-labelledby="job-h"><h2 id="job-h">Backup job</h2><div id="dash-job"></div></section>
    <section class="block" id="dash-transfer-wrap" aria-labelledby="xfer-h"></section>
    <section class="block" aria-labelledby="drive-h"><div class="spread"><h2 id="drive-h">Destination drive</h2><span class="mono muted" id="drive-meta"></span></div><div id="dash-drive"></div></section>
    <section class="block" aria-labelledby="folders-h"><div class="spread"><div class="row"><h2 id="folders-h">Source folders</h2><span id="folders-badge"></span></div><span class="mono muted" id="folders-meta"></span></div><div id="dash-folders"></div></section>
    <section class="stats three" aria-label="Summary" id="dash-summary"></section>
  </div>`;
  const render = () => { renderAll(root); };
  const off = on((what) => { if (what === "state") render(); if (what === "job") renderTransfer(root); });
  render();
  return off;
}

function renderAll(root) {
  const s = store.state;
  if (!s) return;
  renderHead(root, s);
  renderBanners(root, s);
  renderJob(root, s);
  renderTransfer(root);
  renderDrive(root, s);
  renderFolders(root, s);
  renderSummary(root, s);
}

// ---------------------------------------------------------------- head
function renderHead(root, s) {
  const last = s.backup.last_run;
  const busy = jobRunning();
  const canRun = s.drive.connected && s.sources.length > 0 && !busy;
  root.querySelector("#dash-head").innerHTML = `
    <div class="stack-sm">
      <div class="row"><h1>Dashboard</h1>${!s.drive.connected ? badge("warning", "Drive not connected") : busy ? badge("info", "Working") : last && last.status === "completed" && !last.error_count ? badge("success", "Protected") : runBadge(last)}</div>
      <p class="muted small">${esc(s.computer)} · ${plural(s.sources.length, "folder")} · last backup ${esc(last ? ago(last.finished_at || last.started_at) : "never")}</p>
    </div>
    <div class="row wrap">
      <button class="btn ghost" id="btn-help" title="How to use Smart Backup Manager">${icon("description", "sm")}Help</button>
      <button class="btn secondary" id="btn-compare" title="Compare a source folder (master copy) with a destination folder">${icon("search", "sm")}Compare TWO Folders</button>
      <button class="btn secondary" id="btn-verify" ${!s.backup.exists || busy ? "disabled" : ""}>${icon("verified", "sm")}Verify</button>
      <button class="btn primary" id="btn-backup" ${canRun ? "" : "disabled"}>${icon("sync", "sm")}Back up now</button>
      <button class="btn secondary" id="btn-exit" title="Close Smart Backup Manager">${icon("close", "sm")}Exit</button>
    </div>`;
  root.querySelector("#btn-backup").onclick = backupNow;
  root.querySelector("#btn-verify").onclick = () => startVerify();
  root.querySelector("#btn-help").onclick = () => openHelp();
  root.querySelector("#btn-compare").onclick = () => { location.hash = "#/compare"; };
  root.querySelector("#btn-exit").onclick = exitApp;
}

// ---------------------------------------------------------------- banners
function renderBanners(root, s) {
  const out = [];
  if (s.drive.configured && !s.drive.connected) {
    out.push(s.drive.problem
      ? `<div class="banner warning">${icon("warning")}<div class="grow"><strong>Wrong drive connected.</strong> ${esc(s.drive.problem)}</div></div>`
      : `<div class="banner warning">${icon("warning")}<div class="grow"><strong>Backup drive not connected.</strong> Connect <span class="mono">${esc(s.drive.path)}</span> to back up or restore.</div></div>`);
  }
  const u = s.backup.unfinished;
  if (s.drive.connected && u && !jobRunning()) {
    const why = u.reason === "stopped" ? "was stopped" : "did not finish (the drive was disconnected or the app closed)";
    const p = u.progress;
    const reached = p && p.files_total ? ` It had copied ${count(p.files_done)} of ${count(p.files_total)} files${p.bytes_total ? ` (${Math.round(100 * p.bytes_done / p.bytes_total)}%)` : ""}.` : "";
    const left = u.files
      ? `${count(u.files)} ${u.files === 1 ? "file" : "files"} (${bytes(u.bytes)}) still to copy. Resuming copies only these and anything changed since; files already on the drive are not copied again.`
      : "It stopped while looking for changes. Resuming finishes that; files already on the drive are not copied again.";
    out.push(`<div class="banner info">${icon("history")}<div class="grow"><strong>Last backup ${why}${u.at ? " " + esc(ago(u.at)) : ""}.</strong>${reached}
      ${left}</div>
      <button class="btn primary small" id="banner-resume">${icon("sync", "sm")}Resume backup</button></div>`);
  }
  if (s.drive.format_note) out.push(`<div class="banner info">${icon("info")}<div class="grow">${esc(s.drive.format_note)}</div></div>`);
  const missing = s.sources.filter(x => !x.exists);
  if (missing.length) {
    out.push(`<div class="banner warning">${icon("folder_off")}<div class="grow">${plural(missing.length, "source folder")} not found: <span class="mono">${missing.map(m => esc(m.path)).join(", ")}</span>. Files already backed up are kept.</div></div>`);
  }
  root.querySelector("#dash-banners").innerHTML = out.join("");
  const resume = root.querySelector("#banner-resume");
  if (resume) resume.onclick = backupNow;
}

// ---------------------------------------------------------------- job card (Paragon-style)
function renderJob(root, s) {
  const last = s.backup.last_run;
  const names = s.sources.map(x => x.path.split(/[\\/]/).filter(Boolean).pop() || x.path);
  const driveName = s.drive.path ? (s.drive.path.split(/[\\/]/).filter(Boolean).pop() || s.drive.path) : "Not chosen";
  root.querySelector("#dash-job").innerHTML = `<article class="card">
    <div class="job-flow">
      <div class="endpoint"><div class="tile-icon">${icon(s.system === "windows" ? "desktop_windows" : "laptop_mac", "lg")}</div>
        <div class="stack-sm grow"><span class="label">From ${esc(s.computer)}</span>
        <span class="truncate" title="${esc(names.join(", "))}"><strong>${esc(names.slice(0, 3).join(", ") || "No folders")}</strong>${names.length > 3 ? ` <span class="muted">+${names.length - 3} more</span>` : ""}</span></div></div>
      <div class="flow-arrow">${icon("arrow_forward", "lg")}</div>
      <div class="endpoint"><div class="tile-icon">${icon("hard_drive", "lg")}</div>
        <div class="stack-sm grow"><span class="label">To drive</span>
        <span class="truncate"><strong>${esc(driveName)}</strong> <span class="muted small">${esc(s.drive.fs_type ? s.drive.fs_type.toUpperCase() : "")}</span></span></div></div>
    </div>
    <footer class="spread" style="padding-top:16px;border-top:1px solid var(--card-2)">
      <div class="row wrap"><span class="label">Last backup:</span>
        ${last ? `<span class="mono">${esc(date(last.started_at))} · ${esc(last.kind)} · ${count(last.new_count)} new, ${count(last.modified_count)} updated</span> ${runBadge(last)}` : `<span class="muted">No backup yet on this drive</span>`}</div>
      ${last ? `<button class="btn ghost small" id="job-log">${icon("description", "sm")}View log</button>` : ""}
    </footer></article>`;
  const lg = root.querySelector("#job-log");
  if (lg) lg.onclick = () => openLog(last);
}

// ---------------------------------------------------------------- live transfer
function renderTransfer(root) {
  const wrap = root.querySelector("#dash-transfer-wrap");
  const j = store.job;
  if (!wrap) return;
  if (!j) { wrap.innerHTML = ""; return; }
  const kindName = { backup: "Backup", verify: "Verify", restore: "Restore" }[j.kind] || "Task";
  const r = j.result;
  let badgeHtml, title, sub, right = "", bar;
  if (j.done && r) {
    const ok = r.status === "completed" && !r.error_count && !(r.mismatched_count || r.missing_count) && !(r.errors && r.errors.length);
    badgeHtml = badge(r.status === "failed" ? "error" : ok ? "success" : "warning",
                      r.status === "completed" ? (ok ? "Finished" : "Finished with problems") : r.status === "cancelled" ? "Stopped" : "Failed");
    title = `${kindName} ${r.status === "completed" ? "finished" : r.status}`;
    sub = resultLine(j.kind, r);
    bar = `<div class="progress ${r.status === "completed" ? "success" : ""}"><div style="width:${r.status === "completed" ? 100 : pct(j) ?? 0}%"></div></div>`;
  } else {
    const p = pct(j);
    badgeHtml = badge("info", j.phase === "scan" ? "Scanning" : { backup: "Copying", verify: "Checking", restore: "Restoring" }[j.kind] || "Working");
    title = j.phase === "scan" ? "Looking for new and changed files…"
      : { backup: "Copying new and changed files", verify: "Checking files on the drive", restore: "Restoring files" }[j.kind];
    sub = j.phase === "scan" ? `${count(j.files_scanned)} files scanned` :
      `${count(j.files_done)} of ${count(j.files_total)} files · ${count(Math.max(0, j.files_total - j.files_done))} remaining`;
    right = j.phase === "scan" ? "" : `<span class="mono-lg">${j.speed ? bytes(j.speed) + "/s" : "—"}</span>
      <span class="muted small num">${j.eta != null && isFinite(j.eta) ? "~" + duration(j.eta) + " left" : "estimating…"}</span>`;
    bar = `<div class="stack-sm"><div class="spread"><span class="label">Progress</span>
        <span class="mono">${j.phase === "scan" ? "" : `${bytes(j.bytes_done)} / ${bytes(j.bytes_total)} (${p ?? 0}%)`}</span></div>
      <div class="progress ${j.phase === "scan" ? "indeterminate" : ""}" role="progressbar" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${p ?? 0}" aria-label="${kindName} progress"><div style="width:${p ?? 30}%"></div></div></div>`;
  }
  const rows = [];
  if (!j.done && j.file) rows.push(fileRow("description", "var(--info)", j.file, `<span class="label" style="color:var(--info)">${j.kind === "verify" ? "Checking" : "Copying"}</span>`));
  for (const f of j.recent.slice(0, 4)) {
    rows.push(fileRow(f.failed ? "error" : "check_circle", f.failed ? "var(--error)" : "var(--success)", f.file,
      `<span class="label" style="color:${f.failed ? "var(--error)" : "var(--success)"}">${f.failed ? "Failed" : "Done"}</span>`));
  }
  for (const e of j.errors.slice(0, 3)) {
    if (e.file && j.recent.some(x => x.file === e.file)) continue;
    rows.push(fileRow("error", "var(--error)", e.file || e.source || "", `<span class="small" style="color:var(--error)">${esc(e.message || "Error")}</span>`));
  }
  wrap.innerHTML = `
    <div class="spread"><div class="row"><h2 id="xfer-h">${j.done ? "Last task" : "Active transfer"}</h2>${badgeHtml}</div>
      <span class="mono muted">${esc(store.state ? store.state.computer : "")} → ${esc(store.state && store.state.drive.path ? store.state.drive.path : "")}</span></div>
    <article class="card">
      <header class="spread">
        <div class="row"><div class="tile-icon sm info">${icon(j.done ? (r && r.status === "completed" ? "check_circle" : "warning") : "sync")}</div>
          <div class="stack-sm" style="gap:2px"><h3>${esc(title)}</h3><p class="mono muted">${sub}</p></div></div>
        <div class="row" style="align-items:baseline;gap:16px">${right}</div>
      </header>
      ${bar}
      ${rows.length ? `<div class="well stack-sm"><div class="spread label" style="padding-bottom:4px;border-bottom:1px solid color-mix(in srgb,var(--outline-v) 40%,transparent)"><span>Files</span><span>Status</span></div>${rows.join("")}</div>` : ""}
      <div class="spread">
        <span class="muted small">${j.done ? "" : "Stopping is safe: files already copied are kept, and the next backup continues where this one stopped."}</span>
        <div class="row">
          ${j.done && j.kind === "backup" && r && r.run_id ? `<button class="btn secondary small" id="xfer-log">${icon("description", "sm")}View log</button>` : ""}
          ${j.done ? `<button class="btn ghost small" id="xfer-dismiss">Dismiss</button>` : `<button class="btn secondary small" id="xfer-stop">${icon("stop", "sm")}Stop</button>`}
        </div>
      </div>
    </article>`;
  const stop = wrap.querySelector("#xfer-stop");
  if (stop) stop.onclick = () => { stop.disabled = true; stopJob(); };
  const dismiss = wrap.querySelector("#xfer-dismiss");
  if (dismiss) dismiss.onclick = () => { store.job = null; renderTransfer(root); };
  const lg = wrap.querySelector("#xfer-log");
  if (lg) lg.onclick = () => openLog({ id: r.run_id });
}

const pct = (j) => (j.bytes_total ? Math.min(100, Math.round((100 * j.bytes_done) / j.bytes_total)) : (j.files_total ? Math.round((100 * j.files_done) / j.files_total) : null));

function fileRow(ic, color, path, status) {
  return `<div class="spread" style="flex-wrap:nowrap"><div class="row grow"><span class="icon sm" style="color:${color}" aria-hidden="true">${ic}</span>
    <span class="mono truncate" title="${esc(path)}">${esc(path)}</span></div><div class="row">${status}</div></div>`;
}

function resultLine(kind, r) {
  if (kind === "backup") {
    if (r.status === "failed") return esc(r.message || "Failed");
    return `${count(r.new_count)} new · ${count(r.modified_count)} updated · ${count(r.skipped_count)} unchanged · ${bytes(r.bytes_copied)} copied`
      + (r.error_count ? ` · <span style="color:var(--error)">${count(r.error_count)} not copied</span>` : "")
      + (r.duration_s != null ? ` · ${duration(r.duration_s)}` : "");
  }
  if (kind === "verify") return `${count(r.checked)} checked · ${count(r.ok)} OK · ${count(r.mismatched_count)} changed on drive · ${count(r.missing_count)} missing`;
  if (kind === "restore") return `${count(r.restored)} restored to ${esc(r.target)} · ${count((r.skipped_existing || []).length)} skipped (already there)`;
  return esc(r.message || r.status);
}

// ---------------------------------------------------------------- drive + storage bar
function renderDrive(root, s) {
  const el = root.querySelector("#dash-drive");
  const d = s.drive;
  root.querySelector("#drive-meta").textContent = d.fs_type ? `${d.fs_type.toUpperCase()}${d.format_note ? "" : " · Mac + Windows"}` : "";
  if (!d.configured) {
    el.innerHTML = `<article class="card"><div class="empty">${icon("hard_drive", "lg")}<p>No backup drive chosen.</p><a class="btn primary" href="#/setup">Choose a drive</a></div></article>`;
    return;
  }
  const name = d.path.split(/[\\/]/).filter(Boolean).pop() || d.path;
  if (!d.connected) {
    el.innerHTML = `<article class="card"><div class="row"><div class="tile-icon">${icon("hard_drive", "lg")}</div>
      <div class="stack-sm"><div class="row"><h3>${esc(name)}</h3>${badge("warning", "Not connected")}</div><p class="muted small mono">${esc(d.path)}</p></div></div></article>`;
    return;
  }
  const total = d.total_bytes, used = total - d.free_bytes;
  const segs = storageSegments(s, used);
  const shown = segs.filter(x => x.bytes > 0);
  const aria = shown.map(x => `${x.name} ${bytes(x.bytes)}`).join(", ") + `, ${bytes(d.free_bytes)} free`;
  el.innerHTML = `<article class="card">
    <header class="spread">
      <div class="row"><div class="tile-icon">${icon("hard_drive", "lg")}</div>
        <div class="stack-sm" style="gap:2px"><div class="row"><h3>${esc(name)}</h3>${badge("success", "Connected")}</div>
        <p class="muted small">Backup folder <span class="mono">${esc(s.backup.root || d.path)}</span></p></div></div>
      <div class="row" style="align-items:baseline"><span class="num" style="font:600 24px/30px var(--font-display)">${bytes(used)}</span>
        <span class="muted small num">of ${bytes(total)} used · ${bytes(d.free_bytes)} free</span></div>
    </header>
    <div class="stack-sm">
      <div class="segbar" role="img" aria-label="Drive storage: ${esc(aria)}">
        ${shown.map(x => `<span style="width:${(100 * x.bytes) / total}%;background:var(${x.color})" title="${esc(x.name)}: ${bytes(x.bytes)} (${((100 * x.bytes) / total).toFixed(1)}%)"></span>`).join("")}
      </div>
      <div class="spread" style="padding-top:4px">
        <div class="legend">${shown.map(x => `<span class="legend-item"><span class="swatch" style="background:var(${x.color})"></span><span class="small muted">${esc(x.name)}</span><span class="mono">${bytes(x.bytes)}</span></span>`).join("")}
          <span class="legend-item"><span class="swatch free"></span><span class="small muted">Free</span><span class="mono">${bytes(d.free_bytes)}</span></span></div>
        <button class="btn secondary small" id="btn-eject" ${jobRunning() ? "disabled" : ""}>${icon("eject", "sm")}Safely eject</button>
      </div>
    </div></article>`;
  el.querySelector("#btn-eject").onclick = async (e) => {
    e.currentTarget.disabled = true;
    try { await post("/api/drives/eject"); toast("Drive ejected. You can unplug it now.", "success"); }
    catch (err) { toast(err.message, "error"); }
    refresh();
  };
}

/** Segments in fixed order: this computer's folders (series colours, 6th+ folded),
    other computers, old versions, other files on the drive. */
function storageSegments(s, used) {
  const mine = s.sources.filter(x => x.stats && x.stats.bytes > 0).map(x => ({ name: folderName(x), bytes: x.stats.bytes }));
  const segs = [];
  mine.forEach((m, i) => {
    if (i < 5 || mine.length === 6) segs.push({ ...m, color: SERIES[i] });
    else if (i === 5) segs.push({ name: "Other folders", bytes: mine.slice(5).reduce((a, b) => a + b.bytes, 0), color: SERIES[5] });
  });
  const by = s.backup.bytes_by_computer || {};
  const others = Object.entries(by).filter(([c]) => c !== s.computer).reduce((a, [, b]) => a + b, 0);
  const versions = s.backup.versions_bytes || 0;
  const backupTotal = Object.values(by).reduce((a, b) => a + b, 0) + versions;
  segs.push({ name: "Other computers", bytes: others, color: "--s-other-computers" });
  segs.push({ name: "Old versions", bytes: versions, color: "--s-versions" });
  segs.push({ name: "Other files on drive", bytes: Math.max(0, used - backupTotal), color: "--s-other-files" });
  return segs;
}

const folderName = (src) => src.path.split(/[\\/]/).filter(Boolean).pop() || src.path;

// ---------------------------------------------------------------- folder table
function renderFolders(root, s) {
  const el = root.querySelector("#dash-folders");
  const totalFailed = s.sources.reduce((a, x) => a + ((x.stats && x.stats.failed) || 0), 0);
  const totalFiles = s.sources.reduce((a, x) => a + ((x.stats && x.stats.files) || 0), 0);
  root.querySelector("#folders-badge").innerHTML = totalFailed ? badge("error", plural(totalFailed, "failure")) : "";
  root.querySelector("#folders-meta").textContent = `${plural(s.sources.length, "folder")} · ${count(totalFiles)} files backed up`;
  if (!s.sources.length) {
    el.innerHTML = `<article class="card"><div class="empty">${icon("folder", "lg")}<p>No folders chosen yet.</p><a class="btn primary" href="#/settings">Add folders</a></div></article>`;
    return;
  }
  const totals = s.sources.reduce((a, x) => {
    const st = x.stats || {};
    a.folders += st.folders || 0; a.bytes += st.bytes || 0; return a;
  }, { folders: 0, bytes: 0 });
  const rows = s.sources.map((src, i) => {
    const st = src.stats || {};
    const status = !src.exists ? badge("warning", "Folder missing")
      : st.failed ? badge("error", `${count(st.failed)} failed`)
      : st.pending ? badge("info", `${count(st.pending)} waiting`)
      : !st.files ? badge("", "Not backed up yet") : badge("success", "Backed up");
    const swatch = i < 6 && st.bytes ? `<span class="swatch" style="background:var(${SERIES[Math.min(i, 5)]})"></span>` : `<span class="swatch" style="background:transparent"></span>`;
    return `<tr><td><div class="row">${swatch}${icon(st.failed || !src.exists ? "folder_off" : "folder", "")}
        <div class="stack-sm" style="gap:0;min-width:0"><span class="truncate"><strong>${esc(folderName(src))}</strong></span><span class="mono muted small truncate" title="${esc(src.path)}">${esc(src.path)}</span></div></div></td>
      <td class="r mono">${count(st.folders)}</td><td class="r mono">${count(st.files)}</td><td class="r mono">${bytes(st.bytes)}</td>
      <td class="r mono" style="${st.failed ? "color:var(--error)" : "color:var(--text-2)"}">${count(st.failed)}</td><td class="r">${status}</td></tr>`;
  }).join("");
  el.innerHTML = `<article class="card">
    <div class="well stats">
      <div class="stat"><span class="label">Folders backed up</span><span class="mono-lg">${count(totals.folders)}</span></div>
      <div class="stat"><span class="label">Files backed up</span><span class="mono-lg">${count(totalFiles)}</span></div>
      <div class="stat"><span class="label">Size</span><span class="mono-lg">${bytes(totals.bytes)}</span></div>
      <div class="stat"><span class="label">Failed items</span><span class="mono-lg" style="${totalFailed ? "color:var(--error)" : ""}">${count(totalFailed)}</span></div>
    </div>
    <div class="table-wrap"><table>
      <thead><tr><th>Folder</th><th class="r">Folders</th><th class="r">Files</th><th class="r">Size</th><th class="r">Failed</th><th class="r">Status</th></tr></thead>
      <tbody>${rows}</tbody></table></div>
    ${totalFailed ? `<footer class="banner error">${icon("error")}<div class="grow">${plural(totalFailed, "file")} could not be copied. They are tried again on every backup.</div>
      <button class="btn ghost small" id="see-failures">See why</button><button class="btn secondary small" id="retry-failed" ${jobRunning() || !s.drive.connected ? "disabled" : ""}>Retry failed (${count(totalFailed)})</button></footer>` : ""}
  </article>`;
  const why = el.querySelector("#see-failures");
  if (why) why.onclick = showFailures;
  const retry = el.querySelector("#retry-failed");
  if (retry) retry.onclick = backupNow;
}

async function showFailures() {
  let rows = [];
  try { rows = await get("/api/failures"); } catch (e) { return toast(e.message, "error"); }
  const html = rows.length ? `<div class="table-wrap"><table><thead><tr><th>File</th><th>Reason</th></tr></thead><tbody>
    ${rows.map(r => `<tr><td class="mono small" style="max-width:360px;word-break:break-all">${esc(r.alias)}/${esc(r.rel_path)}</td><td class="small">${esc(r.last_error || "Unknown error")}</td></tr>`).join("")}
    </tbody></table></div>` : `<p class="muted">No failed files.</p>`;
  modal({ title: "Files that could not be copied", subtitle: "Close apps that use these files, fix permissions, then run the backup again.", body: html, wide: true,
          buttons: [{ label: "Close", close: true }, { label: "Retry now", kind: "primary", onClick: (close) => { close(); backupNow(); } }] });
}

// ---------------------------------------------------------------- summary strip
function renderSummary(root, s) {
  const mine = s.sources.reduce((a, x) => a + ((x.stats && x.stats.bytes) || 0), 0);
  const lv = s.last_verify;
  root.querySelector("#dash-summary").innerHTML = `
    <article class="stat-card"><span class="label">Protected data on this computer</span><span class="mono-lg">${bytes(mine)} in ${plural(s.sources.length, "folder")}</span></article>
    <article class="stat-card"><span class="label">Old versions kept</span><span class="mono-lg">${bytes(s.backup.versions_bytes || 0)} · all kept</span></article>
    <article class="stat-card"><span class="label">Last verified</span><span class="mono-lg">${lv ? `${esc(ago(lv.at))} · ${lv.mismatched_count + lv.missing_count ? `<span style="color:var(--error)">${count(lv.mismatched_count + lv.missing_count)} problems</span>` : `${count(lv.ok)} OK`}` : "Never"}</span></article>`;
}
