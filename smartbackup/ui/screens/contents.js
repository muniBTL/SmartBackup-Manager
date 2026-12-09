// Contents: browse what is in the backup (any computer), view files, pick versions, restore.
import { store, on, modal, toast, jobRunning, expectJob } from "../app.js";
import { get, post, fileUrl } from "../api.js";
import { esc, bytes, count, plural, dateNs, versionLabel, icon, badge, kindOf, fileIcon, debounce } from "../util.js";

const TEXT_PREVIEW_LIMIT = 512 * 1024;

export function mount(root) {
  const st = { sources: [], source: null, path: "", listing: null, filter: "", selected: new Set(), file: null, version: "" };
  root.innerHTML = `<div class="page">
    <header class="page-head"><div class="stack-sm"><h1>Contents</h1><p class="muted small">Everything in the backup. Open a file to view it, pick an older version, or restore.</p></div>
      <div class="row"><button class="btn secondary" id="c-restore" disabled>${icon("restore", "sm")}Restore selected</button></div></header>
    <div id="c-body"></div></div>`;
  const body = root.querySelector("#c-body");
  const restoreBtn = root.querySelector("#c-restore");

  async function loadSources() {
    if (!store.state || !store.state.drive.connected) {
      body.innerHTML = `<article class="card"><div class="empty">${icon("hard_drive", "lg")}<p>Connect the backup drive to see its contents.</p></div></article>`;
      return;
    }
    try { st.sources = (await get("/api/browse")).sources; }
    catch (e) { body.innerHTML = `<div class="banner warning">${icon("warning")}<div class="grow">${esc(e.message)}</div></div>`; return; }
    if (!st.sources.length) {
      body.innerHTML = `<article class="card"><div class="empty">${icon("inventory_2", "lg")}<p>The backup is empty. Run a backup first.</p></div></article>`;
      return;
    }
    body.innerHTML = `<div class="browser" id="c-grid">
      <nav class="source-list" aria-label="Backed-up folders" id="c-sources"></nav>
      <article class="card tight" id="c-main"></article>
      <aside class="preview-pane hidden" id="c-preview"></aside></div>`;
    const mineFirst = [...st.sources].sort((a, b) => (a.computer === store.state.computer ? -1 : 0) - (b.computer === store.state.computer ? -1 : 0) || a.computer.localeCompare(b.computer));
    let last = null, html = "";
    for (const s of mineFirst) {
      if (s.computer !== last) { html += `<div class="group">${esc(s.computer || "Earlier backups")}${s.computer === store.state.computer ? " (this computer)" : ""}</div>`; last = s.computer; }
      html += `<button data-sid="${s.id}">${icon("folder", "sm")}<span class="truncate grow">${esc(s.alias.split("/").pop())}</span><span class="mono small muted">${count(s.files)}</span></button>`;
    }
    body.querySelector("#c-sources").innerHTML = html;
    body.querySelectorAll("[data-sid]").forEach(b => (b.onclick = () => openSource(Number(b.dataset.sid))));
    openSource(st.source && st.sources.some(s => s.id === st.source.id) ? st.source.id : mineFirst[0].id, st.source ? st.path : "");
  }

  async function openSource(id, path = "") {
    st.source = st.sources.find(s => s.id === id);
    body.querySelectorAll("[data-sid]").forEach(b => b.setAttribute("aria-current", Number(b.dataset.sid) === id));
    await openFolder(path);
  }

  async function openFolder(path) {
    st.path = path; st.selected.clear(); st.filter = ""; closePreview(); updateRestore();
    const main = body.querySelector("#c-main");
    main.innerHTML = `<div class="progress indeterminate"><div></div></div>`;
    try { st.listing = await get(`/api/browse?source_id=${st.source.id}&path=${encodeURIComponent(path)}`); }
    catch (e) { main.innerHTML = `<div class="banner warning">${icon("warning")}<div class="grow">${esc(e.message)}</div></div>`; return; }
    renderListing();
  }

  function renderListing() {
    const main = body.querySelector("#c-main");
    const L = st.listing;
    const parts = st.path ? st.path.split("/") : [];
    const crumbs = [`<button data-crumb="">${esc(st.source.alias.split("/").pop())}</button>`]
      .concat(parts.map((p, i) => `${icon("chevron_right", "sm")}<button data-crumb="${esc(parts.slice(0, i + 1).join("/"))}">${esc(p)}</button>`)).join("");
    const f = st.filter.toLowerCase();
    const dirs = L.dirs.filter(d => !f || d.name.toLowerCase().includes(f));
    const files = L.files.filter(x => !f || x.name.toLowerCase().includes(f));
    const join = (n) => (st.path ? st.path + "/" : "") + n;
    main.innerHTML = `
      <div class="spread"><nav class="crumbs" aria-label="Folder path">${crumbs}</nav>
        <div class="row"><input class="input" id="c-filter" type="search" placeholder="Filter this folder" style="width:220px" value="${esc(st.filter)}" aria-label="Filter"></div></div>
      ${dirs.length + files.length ? `<div class="table-wrap"><table>
        <thead><tr><th style="width:28px"><input type="checkbox" class="check" id="c-all" aria-label="Select all"></th><th>Name</th><th class="r">Size</th><th class="col-mod">Modified</th><th>Versions</th><th></th></tr></thead>
        <tbody>
          ${dirs.map(d => `<tr class="clickable" data-dir="${esc(join(d.name))}">
            <td><input type="checkbox" class="check" data-sel="${esc(join(d.name))}" ${st.selected.has(join(d.name)) ? "checked" : ""} aria-label="Select ${esc(d.name)}"></td>
            <td><div class="row">${icon("folder", "")}<span class="truncate">${esc(d.name)}</span></div></td>
            <td class="r mono nowrap">${bytes(d.bytes)}</td><td class="muted small nowrap col-mod">${plural(d.files, "file")}</td><td></td><td class="r">${icon("chevron_right", "sm")}</td></tr>`).join("")}
          ${files.map(x => `<tr class="clickable ${st.file && st.file.rel_path === x.rel_path ? "selected" : ""}" data-file="${esc(x.rel_path)}">
            <td><input type="checkbox" class="check" data-sel="${esc(x.rel_path)}" ${st.selected.has(x.rel_path) ? "checked" : ""} aria-label="Select ${esc(x.name)}"></td>
            <td><div class="row">${icon(fileIcon(x.name), "")}<span class="truncate">${esc(x.name)}</span>${x.state === "missing_at_source" ? badge("warning", "Deleted on computer") : ""}</div></td>
            <td class="r mono nowrap">${bytes(x.size)}</td><td class="mono small muted nowrap col-mod">${esc(dateNs(x.mtime_ns))}</td>
            <td class="mono small">${x.versions.length ? count(x.versions.length) : `<span class="muted">—</span>`}</td><td class="r">${icon("visibility", "sm")}</td></tr>`).join("")}
        </tbody></table></div>` : `<div class="empty">${icon(f ? "search" : "folder_open", "lg")}<p>${f ? "Nothing matches the filter." : "This folder is empty."}</p></div>`}`;
    main.querySelectorAll("[data-crumb]").forEach(b => (b.onclick = () => openFolder(b.dataset.crumb)));
    main.querySelectorAll("tr[data-dir]").forEach(tr => (tr.onclick = (e) => { if (!e.target.matches("input")) openFolder(tr.dataset.dir); }));
    main.querySelectorAll("tr[data-file]").forEach(tr => (tr.onclick = (e) => {
      if (e.target.matches("input")) return;
      openPreview(st.listing.files.find(x => x.rel_path === tr.dataset.file));
    }));
    main.querySelectorAll("[data-sel]").forEach(cb => (cb.onchange = () => {
      cb.checked ? st.selected.add(cb.dataset.sel) : st.selected.delete(cb.dataset.sel); updateRestore();
    }));
    const all = main.querySelector("#c-all");
    if (all) all.onchange = () => {
      main.querySelectorAll("[data-sel]").forEach(cb => { cb.checked = all.checked; all.checked ? st.selected.add(cb.dataset.sel) : st.selected.delete(cb.dataset.sel); });
      updateRestore();
    };
    const filter = main.querySelector("#c-filter");
    filter.oninput = debounce(() => {
      st.filter = filter.value;
      const pos = filter.selectionStart;
      renderListing();
      const again = body.querySelector("#c-filter");
      again.focus(); again.setSelectionRange(pos, pos);
    }, 150);
  }

  function updateRestore() {
    restoreBtn.disabled = st.selected.size === 0;
    restoreBtn.innerHTML = `${icon("restore", "sm")}${st.selected.size ? `Restore ${count(st.selected.size)} selected` : "Restore selected"}`;
  }
  restoreBtn.onclick = () => restoreDialog(st.source, [...st.selected].map(p => ({ path: p })));

  // ------------------------------------------------------------ preview pane
  function closePreview() {
    st.file = null;
    const pane = body.querySelector("#c-preview");
    if (pane) { pane.classList.add("hidden"); pane.innerHTML = ""; }
    const grid = body.querySelector("#c-grid");
    if (grid) grid.classList.remove("with-preview");
  }

  function openPreview(file, version = "") {
    st.file = file; st.version = version;
    body.querySelector("#c-grid").classList.add("with-preview");
    body.querySelectorAll("tr[data-file]").forEach(tr => tr.classList.toggle("selected", tr.dataset.file === file.rel_path));
    const pane = body.querySelector("#c-preview");
    pane.classList.remove("hidden");
    const src = fileUrl(st.source.id, file.rel_path, version);
    const kind = kindOf(file.name);
    pane.innerHTML = `<article class="card tight">
      <div class="spread" style="flex-wrap:nowrap"><h3 class="truncate" title="${esc(file.name)}">${esc(file.name)}</h3>
        <button class="btn ghost" id="pv-close" aria-label="Close preview">${icon("close", "sm")}</button></div>
      <div class="viewer" id="pv-view"></div>
      <div class="field"><label class="label" for="pv-ver">Version</label>
        <select class="input" id="pv-ver"><option value="">Current backup copy</option>
        ${file.versions.map(v => `<option value="${esc(v)}" ${v === version ? "selected" : ""}>Before ${esc(versionLabel(v))}</option>`).join("")}</select></div>
      <dl class="kv small">
        <dt>Size</dt><dd class="mono">${version ? "—" : bytes(file.size)}</dd>
        <dt>Modified</dt><dd class="mono">${version ? "—" : esc(dateNs(file.mtime_ns))}</dd>
        <dt>Status</dt><dd>${file.state === "missing_at_source" ? "Deleted on the computer, kept here" : "Backed up"}</dd>
        <dt>Folder</dt><dd class="mono truncate" title="${esc(st.source.alias)}/${esc(file.rel_path)}">${esc(st.source.alias)}</dd>
      </dl>
      <div class="stack-sm">
        <button class="btn primary" id="pv-restore">${icon("restore", "sm")}Restore this ${version ? "version" : "file"}</button>
        <div class="row"><button class="btn secondary grow" id="pv-reveal">${icon("open_in_new", "sm")}Show in ${esc(store.state.file_manager)}</button>
          <a class="btn secondary" href="${esc(fileUrl(st.source.id, file.rel_path, version, true))}" download="${esc(file.name)}">Save copy</a></div>
      </div></article>`;
    renderViewer(pane.querySelector("#pv-view"), kind, src, file);
    pane.querySelector("#pv-close").onclick = closePreview;
    pane.querySelector("#pv-ver").onchange = (e) => openPreview(file, e.target.value);
    pane.querySelector("#pv-restore").onclick = () => restoreDialog(st.source, [{ path: file.rel_path, version: version || null }]);
    pane.querySelector("#pv-reveal").onclick = async () => {
      try { await post("/api/reveal", { source_id: st.source.id, path: file.rel_path, version: version || null }); }
      catch (e) { toast(e.message, "error"); }
    };
  }

  const off = on((what) => {
    if (what === "state" && body.querySelector("#c-grid") == null && store.state.drive.connected) loadSources();
    if (what === "state" && !store.state.drive.connected && body.querySelector("#c-grid")) loadSources();
  });
  loadSources();
  return off;
}

async function renderViewer(el, kind, src, file) {
  const none = (msg) => { el.innerHTML = `<div class="empty">${icon(fileIcon(file.name), "lg")}<p class="small">${esc(msg)}</p></div>`; };
  if (kind === "image") {
    const img = new Image();
    img.alt = file.name;
    img.onerror = () => none("This image type cannot be shown here. Use Show in Finder or Explorer.");
    img.src = src;
    el.innerHTML = ""; el.appendChild(img);
  } else if (kind === "video" || kind === "audio") {
    const media = document.createElement(kind === "video" ? "video" : "audio");
    media.controls = true; media.preload = "metadata"; media.src = src;
    media.onerror = () => none("This format cannot be played here.");
    el.innerHTML = ""; el.appendChild(media);
  } else if (kind === "pdf") {
    el.innerHTML = `<iframe title="${esc(file.name)}" src="${esc(src)}"></iframe>`;
  } else if (kind === "text") {
    if (file.size > TEXT_PREVIEW_LIMIT) return none(`Too large to preview (${bytes(file.size)}).`);
    try {
      const res = await fetch(src);
      if (!res.ok) throw new Error();
      const text = await res.text();
      el.innerHTML = `<pre class="selectable">${esc(text)}</pre>`;
    } catch (_) { none("Could not read this file."); }
  } else {
    none("No preview for this file type. Use Show in Finder or Explorer, or restore it.");
  }
}

/** Restore dialog: where to, and whether to overwrite. items: [{path, version}] */
export function restoreDialog(source, items) {
  if (jobRunning()) return toast("Another task is running. Wait for it to finish.", "warning");
  const n = items.length;
  const m = modal({
    title: n === 1 ? `Restore ${items[0].path.split("/").pop()}` : `Restore ${count(n)} items`,
    subtitle: `From ${esc(source.alias)}${items.some(i => i.version) ? " (older version)" : ""}`,
    body: `<div class="field"><label class="label" for="r-target">Restore to folder</label>
        <input class="input mono" id="r-target" placeholder="Leave empty for a new folder in your home folder" autofocus>
        <span class="small muted">Files go into <span class="mono">&lt;folder&gt;/${esc(source.alias)}/…</span> with their original names. Empty = a new dated folder in your home folder, so nothing is overwritten.</span></div>
      <label class="radio-card"><input type="checkbox" class="check" id="r-over"><div class="stack-sm" style="gap:2px"><strong>Replace files that already exist there</strong>
        <span class="small muted">Off: existing files are left alone and reported as skipped.</span></div></label>`,
    buttons: [{ label: "Cancel", close: true }, { label: "Restore", kind: "primary", icon: "restore", onClick: async (close, btn) => {
      const target = m.body.querySelector("#r-target").value.trim() || null;
      const overwrite = m.body.querySelector("#r-over").checked;
      btn.disabled = true;
      try {
        expectJob("restore");
        await post("/api/restore", { items: items.map(i => ({ source_id: source.id, path: i.path, version: i.version || null })), target, overwrite });
        close();
        toast("Restore started. Progress shows on the Dashboard.");
      } catch (e) { store.job = null; btn.disabled = false; toast(e.message, "error"); }
    } }],
  });
}
