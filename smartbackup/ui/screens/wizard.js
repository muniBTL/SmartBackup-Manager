// First-run setup: 1 folders -> 2 drive -> 3 review, then the first backup (via the preview).
import { store, refresh, backupNow, toast, go } from "../app.js";
import { put } from "../api.js";
import { esc, bytes, icon, badge, plural } from "../util.js";
import { chooseFolder, addSource, removeSource, sourcesList, drivesPicker, setDestination } from "./pickers.js";

const STEPS = ["Choose folders", "Choose drive", "Review"];

export function mount(root) {
  let step = store.state && store.state.sources.length ? (store.state.drive.configured ? 2 : 1) : 0;
  root.innerHTML = `<div class="wizard">
    <div class="stack-sm"><div class="row"><div class="brand-mark">${icon("inventory_2")}</div><h1>Set up Smart Backup</h1></div>
      <p class="muted">Three steps: pick what to protect, pick the backup drive, and start the first backup.</p></div>
    <div class="steps" id="wz-steps"></div>
    <article class="card" id="wz-body"></article>
    <div class="spread"><button class="btn ghost" id="wz-skip">Skip for now</button>
      <div class="row"><button class="btn secondary" id="wz-back">${icon("arrow_back", "sm")}Back</button>
      <button class="btn primary" id="wz-next">Continue${icon("arrow_forward", "sm")}</button></div></div></div>`;
  const body = root.querySelector("#wz-body");
  const next = root.querySelector("#wz-next");
  const back = root.querySelector("#wz-back");

  const render = async () => {
    const s = await refresh();
    root.querySelector("#wz-steps").innerHTML = STEPS.map((t, i) =>
      `<div class="step ${i < step ? "done" : i === step ? "current" : ""}"><div class="bar"></div><span class="label">${i + 1}. ${t}</span></div>`).join("");
    back.disabled = step === 0;
    if (step === 0) {
      body.innerHTML = `<div class="spread"><div class="stack-sm" style="gap:2px"><h2>What should be backed up?</h2>
          <p class="muted small">Add the folders you care about. Everything inside them is included.</p></div>
        <button class="btn secondary" id="wz-add">${icon("add", "sm")}Add folder</button></div>
        <div id="wz-list">${sourcesList(s)}</div>`;
      body.querySelector("#wz-add").onclick = async () => { if (await addSource(await chooseFolder())) render(); };
      body.querySelectorAll("[data-remove]").forEach(b => (b.onclick = async () => { await removeSource(Number(b.dataset.remove)); render(); }));
      next.disabled = s.sources.length === 0;
      next.innerHTML = `Continue${icon("arrow_forward", "sm")}`;
    } else if (step === 1) {
      body.innerHTML = `<div class="stack-sm" style="gap:2px"><h2>Where should backups go?</h2>
        <p class="muted small">Choose an external drive. <strong>exFAT</strong> drives work on both Mac and Windows.</p></div><div id="wz-drives"></div>`;
      drivesPicker(body.querySelector("#wz-drives"), s.drive.path, async (p) => { if (await setDestination(p)) render(); });
      next.disabled = !s.drive.configured;
      next.innerHTML = `Continue${icon("arrow_forward", "sm")}`;
    } else {
      body.innerHTML = `<div class="stack-sm" style="gap:2px"><h2>Ready for the first backup</h2>
          <p class="muted small">The first backup copies everything; later ones copy only new and changed files.</p></div>
        <dl class="kv">
          <dt>Folders</dt><dd>${esc(plural(s.sources.length, "folder"))}</dd>
          <dt>Drive</dt><dd class="mono">${esc(s.drive.path || "")} ${s.drive.connected ? "" : badge("warning", "Not connected")}</dd>
          <dt>Format</dt><dd>${esc((s.drive.fs_type || "unknown").toUpperCase())}</dd>
          <dt>Free space</dt><dd class="mono">${s.drive.connected ? bytes(s.drive.free_bytes) : "—"}</dd>
          <dt>Old versions</dt><dd>All kept</dd>
        </dl>
        ${s.drive.format_note ? `<div class="banner info">${icon("info")}<div class="grow">${esc(s.drive.format_note)}</div></div>` : ""}
        <div class="field"><label class="label" for="wz-name">This computer's name in the backup</label>
          <input class="input" id="wz-name" value="${esc(s.computer)}">
          <span class="small muted">Files go into <span class="mono">SmartBackup/data/${esc(s.computer)}/…</span> so several computers can share the drive.</span></div>`;
      next.disabled = !s.drive.connected;
      next.innerHTML = `${icon("sync", "sm")}Start first backup`;
    }
  };

  next.onclick = async () => {
    if (step < 2) { step++; return render(); }
    const name = root.querySelector("#wz-name").value.trim();
    try { await put("/api/settings", { computer_name: name || store.state.computer }); } catch (e) { return toast(e.message, "error"); }
    await refresh();
    await go("#/dashboard");
    backupNow();
  };
  back.onclick = () => { if (step > 0) { step--; render(); } };
  root.querySelector("#wz-skip").onclick = () => { sessionStorage.setItem("sbm-skip-setup", "1"); location.hash = "#/dashboard"; };
  render();
}
