// Settings: folders, drive, computer name, exclusions, verification.
import { store, on, refresh, toast, startVerify, jobRunning, confirmDialog, openAbout, openHelp } from "../app.js";
import { get, put } from "../api.js";
import { esc, icon, badge, ago, count } from "../util.js";
import { chooseFolder, addSource, removeSource, sourcesList, drivesPicker, setDestination } from "./pickers.js";

export function mount(root) {
  root.innerHTML = `<div class="page">
    <header class="page-head"><div class="stack-sm"><h1>Settings</h1><p class="muted small">Changes are saved when you press Save in each section.</p></div></header>
    <section class="block"><div class="spread"><h2>Source folders</h2><button class="btn secondary" id="st-add">${icon("add", "sm")}Add folder</button></div>
      <article class="card" id="st-sources"></article></section>
    <section class="block"><h2>Backup drive</h2><article class="card" id="st-drive"></article></section>
    <section class="block"><h2>This computer</h2><article class="card" id="st-computer"></article></section>
    <section class="block"><h2>Excluded files and folders</h2><article class="card" id="st-excl"></article></section>
    <section class="block"><h2>Verification</h2><article class="card" id="st-verify"></article></section>
    <section class="block"><h2>About</h2><article class="card"><div class="spread">
      <span class="muted small">Version, developer and owner of this software.</span>
      <div class="row wrap"><button class="btn ghost" id="st-help">${icon("description", "sm")}User manual</button>
        <button class="btn secondary" id="st-about">${icon("info", "sm")}About Smart Backup Manager</button></div></div></article></section>
  </div>`;
  root.querySelector("#st-about").onclick = openAbout;
  root.querySelector("#st-help").onclick = () => openHelp();

  const renderSources = () => {
    const el = root.querySelector("#st-sources");
    el.innerHTML = sourcesList(store.state) + `<p class="small muted">Removing a folder stops future backups of it. Files already backed up stay on the drive.</p>`;
    el.querySelectorAll("[data-remove]").forEach(b => (b.onclick = async () => {
      if (await confirmDialog("Remove folder?", "Future backups will skip this folder. Its files already in the backup are kept.", "Remove", "danger")) {
        await removeSource(Number(b.dataset.remove));
      }
    }));
  };
  root.querySelector("#st-add").onclick = async () => { await addSource(await chooseFolder()); };

  const renderDrive = () => {
    const s = store.state, el = root.querySelector("#st-drive");
    el.innerHTML = `<div class="spread"><div class="stack-sm" style="gap:2px"><span class="label">Current</span>
        <div class="row"><span class="mono">${esc(s.drive.path || "None")}</span>
        ${s.drive.configured ? (s.drive.connected ? badge("success", (s.drive.fs_type || "").toUpperCase() || "Connected") : badge("warning", "Not connected")) : ""}</div></div>
        <button class="btn secondary small" id="st-change">Change drive</button></div>
      ${s.drive.format_note ? `<div class="banner info">${icon("info")}<div class="grow">${esc(s.drive.format_note)}</div></div>` : ""}
      <div id="st-drives" class="hidden"></div>
      <p class="small muted">Old versions of changed files are always kept; nothing in the backup is deleted automatically.</p>`;
    el.querySelector("#st-change").onclick = () => {
      const box = el.querySelector("#st-drives");
      box.classList.remove("hidden");
      drivesPicker(box, s.drive.path, async (p) => {
        if (jobRunning()) return toast("Wait for the current task to finish.", "warning");
        if (await setDestination(p)) toast("Backup drive changed.", "success");
      });
    };
  };

  const renderComputer = () => {
    const s = store.state, el = root.querySelector("#st-computer");
    el.innerHTML = `<div class="field"><label class="label" for="st-name">Name in the backup</label>
        <div class="row"><input class="input" id="st-name" value="${esc(s.computer)}" style="max-width:360px"><button class="btn secondary" id="st-name-save">Save</button></div>
        <span class="small muted">This computer's files are stored in <span class="mono">SmartBackup/data/${esc(s.computer)}/</span>. Renaming starts a new folder, and the next backup copies everything again.</span></div>
      <dl class="kv small"><dt>System</dt><dd>${s.system === "windows" ? "Windows" : "macOS"}</dd>
        ${s.backup.computers && s.backup.computers.length ? `<dt>Computers on this drive</dt><dd>${s.backup.computers.map(esc).join(", ")}</dd>` : ""}</dl>`;
    el.querySelector("#st-name-save").onclick = async () => {
      const v = el.querySelector("#st-name").value.trim();
      if (v === s.computer) return;
      if (!(await confirmDialog("Rename this computer?", `Backups will go to a new folder "${v}". The existing folder stays on the drive.`, "Rename"))) return;
      try { await put("/api/settings", { computer_name: v }); await refresh(); toast("Saved.", "success"); } catch (e) { toast(e.message, "error"); }
    };
  };

  const renderExclusions = () => {
    const el = root.querySelector("#st-excl");
    el.innerHTML = `<div class="field"><label class="label" for="st-ex">One pattern per line</label>
        <textarea class="input" id="st-ex" spellcheck="false">${esc(store.state.exclusions.join("\n"))}</textarea>
        <span class="small muted">A name such as <span class="mono">node_modules</span> or <span class="mono">*.tmp</span> matches anywhere; a path such as <span class="mono">Library/Caches</span> matches that folder.</span></div>
      <div class="row"><button class="btn primary" id="st-ex-save">Save</button></div>`;
    el.querySelector("#st-ex-save").onclick = async () => {
      const list = el.querySelector("#st-ex").value.split("\n").map(x => x.trim()).filter(Boolean);
      try { await put("/api/settings", { exclusions: list }); await refresh(); toast("Exclusions saved.", "success"); } catch (e) { toast(e.message, "error"); }
    };
  };

  const renderVerify = () => {
    const s = store.state, el = root.querySelector("#st-verify"), lv = s.last_verify;
    el.innerHTML = `<div class="stack-sm">
        <label class="radio-card"><input type="radio" name="vm" value="quick" ${s.verify_mode === "quick" ? "checked" : ""}>
          <div class="stack-sm" style="gap:2px"><strong>Quick</strong><span class="small muted">Checks that every file is present with the right size and date. Takes seconds.</span></div></label>
        <label class="radio-card"><input type="radio" name="vm" value="full" ${s.verify_mode === "full" ? "checked" : ""}>
          <div class="stack-sm" style="gap:2px"><strong>Full</strong><span class="small muted">Reads every file and compares its fingerprint (SHA-256). Finds silent damage; takes as long as reading the whole backup.</span></div></label></div>
      <div class="spread"><span class="small muted">Last verified: ${lv ? `${esc(ago(lv.at))} (${esc(lv.mode)}, ${count(lv.ok)} OK, ${count(lv.mismatched_count + lv.missing_count)} problems)` : "never"}</span>
        <button class="btn secondary" id="st-verify-now" ${!s.backup.exists || jobRunning() ? "disabled" : ""}>${icon("verified", "sm")}Verify now</button></div>`;
    el.querySelectorAll("input[name=vm]").forEach(r => (r.onchange = async () => {
      try { await put("/api/settings", { verify_mode: r.value }); await refresh(); } catch (e) { toast(e.message, "error"); }
    }));
    el.querySelector("#st-verify-now").onclick = () => { startVerify(); location.hash = "#/dashboard"; };
  };

  const renderAll = () => { renderSources(); renderDrive(); renderComputer(); renderExclusions(); renderVerify(); };
  let lastKey = "";
  const off = on((what) => {
    if (what !== "state") return;
    // re-render only when something shown here changed, so typing is not interrupted by the 5 s refresh
    const s = store.state;
    const key = JSON.stringify([s.sources, s.drive.path, s.drive.connected, s.computer, s.verify_mode, s.last_verify, !!s.jobs.current]);
    if (key !== lastKey) { lastKey = key; renderSources(); renderDrive(); renderComputer(); renderVerify(); }
  });
  renderAll();
  return off;
}
