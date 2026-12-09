// Preview: a dry run before every backup. Counts, size vs free space, notes, and "View files".
import { modal, store, on, startBackup, toast } from "../app.js";
import { post } from "../api.js";
import { esc, bytes, count, plural, icon } from "../util.js";

export function openPreview() {
  const m = modal({
    title: "Back up now", subtitle: "Checking what has changed since the last backup…", wide: true,
    body: `<div class="stack" id="pv"><div class="stack-sm"><span class="label" id="pv-scan">Scanning folders…</span>
      <div class="progress indeterminate"><div></div></div></div></div>`,
    buttons: [{ label: "Cancel", close: true }, { label: "Start backup", kind: "primary", icon: "sync", id: "pv-start", onClick: (close) => { close(); startBackup(); } }],
    onClose: () => off(),
  });
  const startBtn = m.el.querySelector("#pv-start");
  startBtn.disabled = true;
  const off = on((what) => {
    if (what === "scan" && store.scan) {
      const label = m.el.querySelector("#pv-scan");
      if (label) label.textContent = `Scanning ${store.scan.source || ""}: ${count(store.scan.files_scanned)} files`;
    }
  });
  post("/api/preview?details=true").then((res) => {
    off();
    render(m, res);
    startBtn.disabled = !res.enough_space;
    if (!res.enough_space) startBtn.textContent = "Not enough space";
  }).catch((e) => {
    off();
    m.body.innerHTML = `<div class="banner error">${icon("error")}<div class="grow">${esc(e.message)}</div></div>`;
  });
}

function render(m, res) {
  const t = res.totals;
  m.el.querySelector(".modal-head p").textContent = t.files_to_copy
    ? `${plural(t.files_to_copy, "file")} to copy (${bytes(t.bytes_to_copy)}) from ${res.computer}`
    : "Everything is already backed up. Running a backup will just confirm it.";
  const notes = [];
  if (!res.enough_space) notes.push(["error", "error", `Not enough space on the drive: ${bytes(t.bytes_to_copy)} to copy, ${bytes(res.free_bytes)} free.`]);
  if (res.format_note) notes.push(["info", "info", res.format_note]);
  if (t.cloud_not_downloaded) notes.push(["warning", "warning", `${plural(t.cloud_not_downloaded, "file")} are online-only in iCloud or OneDrive and will be skipped. Download them first to back them up.`]);
  if (t.scan_errors) notes.push(["warning", "warning", `${plural(t.scan_errors, "item")} could not be read (permissions). They are listed in the log after the backup.`]);
  if (t.name_collisions) notes.push(["warning", "warning", `${plural(t.name_collisions, "file")} differ from another only by upper/lower case; the drive cannot store both.`]);
  for (const s of res.sources) if (s.error) notes.push(["warning", "folder_off", s.error]);

  const tile = (label, n, sub, color) => `<div class="stat-card"><span class="label">${label}</span>
    <span class="mono-lg" style="${color ? `color:${color}` : ""}">${count(n)}</span>${sub ? `<span class="small muted">${sub}</span>` : ""}</div>`;
  m.body.innerHTML = `
    ${notes.map(([k, ic, text]) => `<div class="banner ${k}">${icon(ic)}<div class="grow">${esc(text)}</div></div>`).join("")}
    <div class="stats">
      ${tile("New", t.new, "not in the backup yet")}
      ${tile("Changed", t.modified + t.retry, t.retry ? `${count(t.retry)} retried from before` : "old copy kept as a version")}
      ${tile("Unchanged", t.unchanged, "skipped")}
      ${tile("Deleted on this computer", t.missing, "kept in the backup")}
    </div>
    <div class="well spread"><div class="stack-sm" style="gap:2px"><span class="label">To copy</span><span class="mono-lg">${bytes(t.bytes_to_copy)}</span></div>
      <div class="stack-sm" style="gap:2px;text-align:right"><span class="label">Free on drive</span><span class="mono-lg" style="${res.enough_space ? "" : "color:var(--error)"}">${bytes(res.free_bytes)}</span></div></div>
    <details class="stack-sm" id="pv-files"><summary class="btn ghost small" style="display:inline-flex">${icon("visibility", "sm")}View files</summary>
      <div class="stack-sm" style="margin-top:12px">
        <div class="segmented" role="tablist">${["new", "modified", "retry", "missing"].map((k, i) =>
          `<button role="tab" data-tab="${k}" aria-selected="${i === 0}">${{ new: "New", modified: "Changed", retry: "Retry", missing: "Deleted" }[k]} (${count(k === "modified" ? t.modified : t[k])})</button>`).join("")}</div>
        <div id="pv-list" class="well" style="max-height:300px;overflow:auto"></div>
      </div></details>`;
  const showTab = (k) => {
    m.body.querySelectorAll("[data-tab]").forEach(b => b.setAttribute("aria-selected", b.dataset.tab === k));
    const items = [];
    for (const s of res.sources) for (const f of ((s.files || {})[k] || [])) items.push({ ...f, alias: s.alias || s.path.split(/[\\/]/).pop() });
    const total = k === "modified" ? t.modified : t[k];
    m.body.querySelector("#pv-list").innerHTML = items.length
      ? `<table><tbody>${items.map(f => `<tr><td class="mono small" style="word-break:break-all">${esc(f.alias)}/${esc(f.path)}</td><td class="r mono small muted">${f.size != null ? bytes(f.size) : ""}</td></tr>`).join("")}</tbody></table>
         ${total > items.length ? `<p class="small muted" style="padding-top:8px">Showing the first ${count(items.length)} of ${count(total)}.</p>` : ""}`
      : `<p class="muted small">None.</p>`;
  };
  m.body.querySelectorAll("[data-tab]").forEach(b => (b.onclick = () => showTab(b.dataset.tab)));
  showTab("new");
}
