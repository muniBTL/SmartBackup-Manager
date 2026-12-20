// Folder and drive pickers shared by the setup wizard and Settings.
import { modal, toast, refresh } from "../app.js";
import { get, post, put, del, nativePicker } from "../api.js";
import { esc, bytes, icon, badge } from "../util.js";

/** Ask for a folder: the native dialog in the app window, otherwise a path box with suggestions. */
export async function chooseFolder(title = "Add a folder to back up", start = "") {
  const native = nativePicker();
  if (native) {
    try { return await native(start); } catch (e) { toast(String(e), "error"); return null; }
  }
  // The app window's own folder dialog, opened by the server (works whatever the page's script policy).
  try {
    const r = await post("/api/pick-folder", { start: start || "" });
    if (r.available) return r.path || null;
  } catch (e) { toast(e.message, "error"); return null; }
  let suggestions = [];
  try { suggestions = await get("/api/suggested-folders"); } catch (_) { /* optional */ }
  return new Promise((resolve) => {
    let done = false;
    const m = modal({
      title, onClose: () => { if (!done) resolve(null); },
      body: `<div class="field"><label class="label" for="fp-path">Folder path</label>
          <input class="input mono" id="fp-path" placeholder="/Users/you/Documents  or  C:\\Users\\you\\Documents" value="${esc(start)}" autofocus></div>
        ${suggestions.length ? `<div class="stack-sm"><span class="label">Common folders</span><div class="row wrap">
          ${suggestions.map(s => `<button class="chip" data-path="${esc(s.path)}">${icon("folder", "sm")}${esc(s.name)}</button>`).join("")}</div></div>` : ""}`,
      buttons: [{ label: "Cancel", close: true }, { label: "Add", kind: "primary", onClick: (close) => {
        const v = m.body.querySelector("#fp-path").value.trim();
        if (!v) return;
        done = true; resolve(v); close();
      } }],
    });
    m.body.querySelectorAll("[data-path]").forEach(b => (b.onclick = () => { done = true; resolve(b.dataset.path); m.close(); }));
    m.body.querySelector("#fp-path").onkeydown = (e) => { if (e.key === "Enter") m.el.querySelector(".modal-foot .btn.primary").click(); };
  });
}

/** Add a source folder through the API; returns true when added. */
export async function addSource(path) {
  if (!path) return false;
  try { await post("/api/sources", { path }); await refresh(); return true; }
  catch (e) { toast(e.message, "error"); return false; }
}

export async function removeSource(id) {
  try { await del(`/api/sources/${id}`); await refresh(); toast("Folder removed. Its files stay in the backup."); }
  catch (e) { toast(e.message, "error"); }
}

/** The folder list with remove buttons. */
export function sourcesList(state, { removable = true } = {}) {
  if (!state.sources.length) return `<div class="empty">${icon("folder", "lg")}<p>No folders yet.</p></div>`;
  return `<div class="list">${state.sources.map(s => `<div class="list-row">
      <div class="tile-icon sm">${icon(s.exists ? "folder" : "folder_off")}</div>
      <div class="stack-sm grow" style="gap:0"><strong class="truncate">${esc(s.path.split(/[\\/]/).filter(Boolean).pop() || s.path)}</strong>
        <span class="mono small muted truncate" title="${esc(s.path)}">${esc(s.path)}</span></div>
      ${s.exists ? "" : badge("warning", "Not found")}
      ${removable ? `<button class="btn ghost small" data-remove="${s.id}" aria-label="Remove ${esc(s.path)}">${icon("delete", "sm")}Remove</button>` : ""}
    </div>`).join("")}</div>`;
}

/** Drive choices; onPick(path). The chosen one is highlighted. */
export async function drivesPicker(container, current, onPick) {
  container.innerHTML = `<div class="progress indeterminate"><div></div></div>`;
  let drives = [];
  try { drives = await get("/api/drives"); } catch (e) { toast(e.message, "error"); }
  const cards = drives.map(d => `<button class="pick" data-drive="${esc(d.path)}" aria-pressed="${current === d.path}" ${d.writable ? "" : "disabled"}>
      <div class="tile-icon">${icon("hard_drive", "lg")}</div>
      <div class="stack-sm grow" style="gap:2px"><div class="row"><strong>${esc(d.name)}</strong>
        ${d.cross_platform ? badge("success", d.fs_type.toUpperCase() + " · Mac + Windows") : badge("warning", (d.fs_type || "?").toUpperCase() + (d.fs_type === "ntfs" ? " · read-only on Mac" : " · one system only"))}
        ${d.writable ? "" : badge("error", "Read-only")}</div>
        <span class="mono small muted">${esc(d.path)} · ${bytes(d.free_bytes)} free of ${bytes(d.total_bytes)}</span></div>
      ${current === d.path ? icon("check_circle", "fill") : ""}</button>`).join("");
  container.innerHTML = `<div class="stack-sm">
    ${drives.length ? cards : `<div class="banner info">${icon("info")}<div class="grow">No external drive found. Plug one in, then press Refresh. For a Mac and Windows backup, format it as <strong>exFAT</strong>.</div></div>`}
    <div class="row wrap"><button class="btn ghost small" id="dr-refresh">${icon("refresh", "sm")}Refresh</button>
      <button class="btn ghost small" id="dr-other">${icon("folder_open", "sm")}Use another folder…</button></div></div>`;
  container.querySelectorAll("[data-drive]").forEach(b => (b.onclick = () => onPick(b.dataset.drive)));
  container.querySelector("#dr-refresh").onclick = () => drivesPicker(container, current, onPick);
  container.querySelector("#dr-other").onclick = async () => {
    const p = await chooseFolder("Choose a destination folder", current || "");
    if (p) onPick(p);
  };
}

export async function setDestination(path) {
  try { await put("/api/settings", { destination: path }); await refresh(); return true; }
  catch (e) { toast(e.message, "error"); return false; }
}
