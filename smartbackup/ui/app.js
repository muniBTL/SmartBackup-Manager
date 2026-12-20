// App shell: router, shared state, live job progress, modals, toasts, shared actions.
import { get, post, listen, isLocked } from "./api.js";
import { esc, icon, bytes, h, badge, duration } from "./util.js";
import * as dashboard from "./screens/dashboard.js";
import * as contents from "./screens/contents.js";
import * as historyScreen from "./screens/history.js";
import * as settings from "./screens/settings.js";
import * as wizard from "./screens/wizard.js";
import * as compare from "./screens/compare.js";
import { openPreview } from "./screens/preview.js";

const ROUTES = { dashboard, contents, history: historyScreen, settings, setup: wizard, compare };
const content = document.getElementById("content");

// ---------------------------------------------------------------- shared state
export const store = { state: null, job: null, scan: null, connected: true };
const listeners = new Set();
export function on(fn) { listeners.add(fn); return () => listeners.delete(fn); }
function emit(what) { for (const fn of [...listeners]) { try { fn(what); } catch (e) { console.error(e); } } }

export async function refresh() {
  try {
    store.state = await get("/api/state");
  } catch (e) {
    toast(e.message, "error");
    return store.state;
  }
  if (isLocked()) return store.state;
  const cur = store.state.jobs.current;
  if (cur && (!store.job || store.job.done || store.job.kind !== cur.kind)) {
    store.job = newJob(cur.kind, cur.run_id); // page opened while a job runs
  }
  const last = store.state.jobs.last;
  if (!cur && store.job && !store.job.done && Date.now() - store.job.startedAt > 3000 && last && last.kind === store.job.kind) {
    // Missed the "done" event (e.g. the event stream reconnected): finish from the server's record.
    track({ ...(last.result || {}), job: last.kind, type: "done", status: last.status, run_id: last.run_id,
            message: (last.result && last.result.message) || last.error });
  }
  emit("state");
  renderSidebar();
  return store.state;
}

export const needsSetup = (s) => !s || !s.drive.configured || s.sources.length === 0;

// ---------------------------------------------------------------- live progress
// Call before starting a job from the UI so its finish is announced even if it ends instantly.
export function expectJob(kind) { store.job = newJob(kind); emit("job"); }

function newJob(kind, runId) {
  return { kind, run_id: runId ?? null, startedAt: Date.now(), done: false, files_done: 0, files_total: 0,
           bytes_done: 0, bytes_total: 0, file: null, recent: [], errors: [], samples: [], speed: 0, eta: null,
           phase: "scan", files_scanned: 0, result: null };
}

function track(ev) {
  if (ev.job === "preview") {
    if (ev.type === "scan") { store.scan = ev; emit("scan"); }
    return;
  }
  if (["scan", "copy", "verify", "restore", "error"].includes(ev.type)) {
    if (!store.job || store.job.done || store.job.kind !== ev.job) store.job = newJob(ev.job, ev.run_id);
    const j = store.job;
    if (ev.run_id) j.run_id = ev.run_id;
    if (ev.type === "scan") { j.phase = "scan"; j.files_scanned = ev.files_scanned || 0; j.source = ev.source; }
    if (ev.type === "error") { j.errors.unshift(ev); j.errors = j.errors.slice(0, 50); }
    if ("files_total" in ev) {
      j.phase = "copy";
      if (ev.file && j.file && ev.file !== j.file && !j.recent.some(r => r.file === j.file)) {
        j.recent.unshift({ file: j.file, failed: j.errors.some(e => e.file === j.file) });
        j.recent = j.recent.slice(0, 5);
      }
      Object.assign(j, { files_done: ev.files_done, files_total: ev.files_total,
                         bytes_done: ev.bytes_done, bytes_total: ev.bytes_total, file: ev.file || j.file });
      const now = performance.now() / 1000;
      j.samples.push([now, ev.bytes_done]);
      while (j.samples.length > 2 && now - j.samples[0][0] > 6) j.samples.shift();
      const [t0, b0] = j.samples[0];
      if (now - t0 > 0.5) j.speed = (ev.bytes_done - b0) / (now - t0);
      j.eta = j.speed > 0 ? (ev.bytes_total - ev.bytes_done) / j.speed : null;
    }
    emit("job");
  } else if (ev.type === "done" && ev.job !== "preview") {
    const seenRunning = store.job && store.job.kind === ev.job && !store.job.done;
    if (!store.job || store.job.kind !== ev.job) store.job = newJob(ev.job, ev.run_id);
    Object.assign(store.job, { done: true, result: ev, file: null });
    if (seenRunning) announceDone(ev);  // not for a job replayed on page load
    emit("job");
    refresh();
  }
}

function announceDone(ev) {
  const kind = ev.job;
  if (kind === "backup") {
    const msg = ev.status === "completed"
      ? `Backup finished: ${ev.new_count} new, ${ev.modified_count} updated` + (ev.error_count ? `, ${ev.error_count} could not be copied` : "")
      : ev.status === "cancelled" ? "Backup stopped. The rest will be copied next time." : `Backup failed: ${ev.message || "see the log"}`;
    toast(msg, ev.status === "completed" && !ev.error_count ? "success" : ev.status === "failed" ? "error" : "warning");
  } else if (kind === "verify") {
    const bad = (ev.mismatched_count || 0) + (ev.missing_count || 0);
    toast(ev.status !== "completed" ? `Verify ${ev.status}` : bad ? `Verify found ${bad} problem file(s)` : `Verified ${ev.checked} files: all OK`,
          bad || ev.status === "failed" ? "error" : "success");
  } else if (kind === "restore") {
    toast(ev.status === "completed" ? `Restored ${ev.restored} file(s) to ${ev.target}` : `Restore ${ev.status}`,
          ev.errors && ev.errors.length ? "warning" : "success");
  }
}

export const jobRunning = () => !!(store.state && store.state.jobs.current) || !!(store.job && !store.job.done);

// ---------------------------------------------------------------- shared actions
export async function backupNow() {
  if (jobRunning()) return toast("Another task is running. Wait for it to finish.", "warning");
  openPreview();
}

export async function startBackup() {
  try {
    expectJob("backup");  // before the request: a tiny backup can finish before it returns
    const r = await post("/api/runs");
    if (store.job && store.job.kind === "backup" && store.job.run_id == null) store.job.run_id = r.run_id;
    await refresh();
    if (currentRoute !== "dashboard") location.hash = "#/dashboard";
  } catch (e) { store.job = null; emit("job"); toast(e.message, "error"); }
}

export async function startVerify(mode) {
  try {
    expectJob("verify");
    await post("/api/verify", mode ? { mode } : {});
    refresh();
  } catch (e) { store.job = null; emit("job"); toast(e.message, "error"); }
}

export async function stopJob() {
  try {
    await post("/api/jobs/current/cancel");
    toast("Stopping after the current file…");
  } catch (e) { toast(e.message, "error"); }
}

// ---------------------------------------------------------------- help, about, exit
export const MANUAL_URL = "help/user-manual.html";

/** The user manual (smartbackup/ui/help/user-manual.html), shown inside the app. */
export function openHelp(section = "") {
  modal({
    title: "Smart Backup Manager — User manual", wide: true,
    body: `<iframe class="help-frame" src="${MANUAL_URL}${section ? "#" + esc(section) : ""}" title="User manual"></iframe>`,
    buttons: [
      { label: "Open in browser", icon: "open_in_new", onClick: async () => {
          try { await post("/api/help/open"); } catch (e) { toast(e.message, "error"); } } },
      { label: "Close", kind: "primary", close: true },
    ],
  });
}

export async function openAbout() {
  let a;
  try { a = await get("/api/about"); } catch (e) { return toast(e.message, "error"); }
  modal({
    title: `About ${a.name}`,
    body: `<div class="about">
      <div class="brand-mark about-mark"><span class="icon" aria-hidden="true">inventory_2</span></div>
      <h3 class="about-name">${esc(a.name)}</h3>
      <p class="mono">Version ${esc(a.version)}</p>
      <dl class="kv about-kv">
        <dt>Developer &amp; Owned by</dt><dd><strong>${esc(a.developer)}</strong></dd>
        <dt>Running on</dt><dd class="small muted">${esc(a.os)} · Python ${esc(a.python)}</dd>
      </dl>
      <p class="small muted">Incremental backups from Mac and Windows computers to one external drive.</p></div>`,
    buttons: [{ label: "User manual", icon: "description", onClick: (close) => { close(); openHelp(); } },
              { label: "Close", kind: "primary", close: true }],
  });
}

/** Close the app. A running task is stopped the safe way first (as the Stop button does). */
export async function exitApp() {
  const cur = store.state && store.state.jobs.current;
  const kind = cur ? cur.kind : (store.job && !store.job.done ? store.job.kind : null);
  const ok = kind
    ? await confirmDialog(`Stop the ${kind} and exit?`, kind === "backup"
        ? "The backup stops after the current file. Files already copied are kept, and the next backup continues where this one stopped."
        : `The ${kind} stops after the current file, then Smart Backup Manager closes.`, "Stop and exit", "danger")
    : await confirmDialog("Exit Smart Backup Manager?", "The app closes. Your backup drive and settings are left as they are.", "Exit");
  if (!ok) return;
  try { await post("/api/app/quit", { stop_job: !!kind }); }
  catch (e) { return toast(e.message, "error"); }
  document.body.innerHTML = `<main class="locked" role="status"><div class="card locked-card">
    <h1>Smart Backup Manager is closing</h1>
    <p>${kind ? `Stopping the ${esc(kind)} safely, then the app closes.` : "The app is closing."} If this page stays open (for example in a browser tab), you can close it.</p>
  </div></main>`;
}

// ---------------------------------------------------------------- UI helpers
export function toast(message, kind = "") {
  if (isLocked()) return;
  const ic = { success: "check_circle", error: "error", warning: "warning" }[kind] || "info";
  const el = h(`<div class="toast">${icon(ic, "sm")}<div>${esc(message)}</div></div>`);
  document.getElementById("toasts").appendChild(el);
  setTimeout(() => el.remove(), kind === "error" ? 9000 : 5000);
}

/** Modal dialog. body: HTML string or Node. buttons: [{label, kind, onClick(close) | close:true}] */
const openDialogs = new Set();

export function modal({ title, subtitle = "", body, buttons = [], wide = false, drawer = false, onClose }) {
  const overlay = h(`<div class="overlay ${drawer ? "drawer-overlay" : ""}" role="dialog" aria-modal="true" aria-label="${esc(title)}">
    <div class="${drawer ? "drawer" : "modal" + (wide ? " wide" : "")}">
      <div class="modal-head"><div class="stack-sm"><h2>${esc(title)}</h2>${subtitle ? `<p class="muted small">${subtitle}</p>` : ""}</div>
        <button class="btn ghost" data-close aria-label="Close">${icon("close")}</button></div>
      <div class="modal-body"></div>
      ${buttons.length ? `<div class="modal-foot"></div>` : ""}
    </div></div>`);
  const bodyEl = overlay.querySelector(".modal-body");
  if (typeof body === "string") bodyEl.innerHTML = body; else if (body) bodyEl.appendChild(body);
  const close = () => {
    if (!openDialogs.delete(close)) return;
    overlay.remove(); document.removeEventListener("keydown", onKey); onClose && onClose();
  };
  openDialogs.add(close);
  const onKey = (e) => { if (e.key === "Escape") close(); };
  document.addEventListener("keydown", onKey);
  overlay.addEventListener("click", (e) => { if (e.target === overlay) close(); });
  overlay.querySelector("[data-close]").onclick = close;
  const foot = overlay.querySelector(".modal-foot");
  for (const b of buttons) {
    const btn = h(`<button class="btn ${b.kind || "secondary"}">${b.icon ? icon(b.icon, "sm") : ""}${esc(b.label)}</button>`);
    btn.onclick = () => (b.close ? close() : b.onClick(close, btn));
    if (b.id) btn.id = b.id;
    foot.appendChild(btn);
  }
  document.body.appendChild(overlay);
  (overlay.querySelector("[autofocus]") || overlay.querySelector(".modal-foot .btn:last-child") || overlay.querySelector("[data-close]")).focus();
  return { el: overlay, body: bodyEl, close };
}

export function confirmDialog(title, message, okLabel = "OK", kind = "primary") {
  return new Promise((resolve) => {
    modal({ title, body: `<p>${esc(message)}</p>`, onClose: () => resolve(false),
            buttons: [{ label: "Cancel", close: true }, { label: okLabel, kind, onClick: (close) => { resolve(true); close(); } }] });
  });
}

// ---------------------------------------------------------------- sidebar
function renderSidebar() {
  const s = store.state;
  const side = document.getElementById("side-status");
  if (!s) return;
  const drive = s.drive;
  const driveBadge = !drive.configured ? badge("warning", "No drive chosen")
    : drive.connected ? badge("success", "Drive connected") : badge("warning", "Drive not connected");
  side.innerHTML = `${driveBadge}
    <div class="small muted truncate" title="${esc(drive.path || "")}">${icon("hard_drive", "sm")} ${esc(drive.path ? drive.path.split(/[\\/]/).filter(Boolean).pop() || drive.path : "—")}</div>
    <div class="small muted truncate">${icon(s.system === "windows" ? "desktop_windows" : "laptop_mac", "sm")} ${esc(s.computer)}</div>`;
  renderMiniJob();
}

function renderMiniJob() {
  const el = document.getElementById("mini-job");
  const j = store.job;
  if (!j || j.done || currentRoute === "dashboard") { el.classList.add("hidden"); return; }
  const pct = j.bytes_total ? Math.round((100 * j.bytes_done) / j.bytes_total) : null;
  const name = { backup: "Backing up", verify: "Verifying", restore: "Restoring" }[j.kind] || "Working";
  el.classList.remove("hidden");
  el.innerHTML = `<div class="spread"><span class="label">${name}</span><span class="mono small">${pct === null ? "…" : pct + "%"}</span></div>
    <div class="progress ${pct === null ? "indeterminate" : ""}"><div style="width:${pct ?? 30}%"></div></div>
    <a href="#/dashboard" class="small">Show progress</a>`;
}
on((what) => { if (what === "job") renderMiniJob(); });

// ---------------------------------------------------------------- router
let currentRoute = null;
let unmount = null;

let navWaiters = [];
// Navigate and resolve once the new screen is mounted (so a dialog opened afterwards stays open).
export function go(hash) {
  if (location.hash === hash) return Promise.resolve();
  return new Promise((resolve) => { navWaiters.push(resolve); location.hash = hash; });
}

async function route() {
  if (isLocked()) return;
  for (const close of [...openDialogs]) close();  // dialogs belong to the screen they were opened on
  const name = (location.hash.replace(/^#\//, "").split("?")[0]) || "dashboard";
  if (!store.state) await refresh();
  if (isLocked()) return;
  let target = ROUTES[name] ? name : "dashboard";
  if (needsSetup(store.state) && !["setup", "settings", "compare"].includes(target) && !sessionStorage.getItem("sbm-skip-setup")) {
    target = "setup";
    if (name !== "setup") { history.replaceState(null, "", "#/setup"); }
  }
  if (unmount) { try { unmount(); } catch (e) { console.error(e); } unmount = null; }
  currentRoute = target;
  document.querySelectorAll(".nav a").forEach(a => { if (a.dataset.route === target) a.setAttribute("aria-current", "page"); else a.removeAttribute("aria-current"); });
  content.innerHTML = "";
  content.scrollTop = 0;
  unmount = await ROUTES[target].mount(content) || null;
  renderMiniJob();
  const waiters = navWaiters; navWaiters = [];
  waiters.forEach(r => r());
}

window.addEventListener("hashchange", route);
listen(track, (ok) => {
  if (ok && !store.connected) refresh();
  store.connected = ok;
});
// Drives come and go: refresh state every 5 s while idle so "connected" stays true to life.
let ticks = 0;  // every 5 s when idle; every 15 s while a job runs (events carry progress then)
setInterval(() => {
  ticks++;
  if (!isLocked() && document.visibilityState === "visible" && (!jobRunning() || ticks % 3 === 0)) refresh();
}, 5000);
route();

export { bytes, duration };
