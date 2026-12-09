// History: every run (this computer, or all), and each run's log in a side drawer.
import { store, on, modal, toast } from "../app.js";
import { get } from "../api.js";
import { esc, bytes, count, date, duration, icon, runBadge } from "../util.js";

export function mount(root) {
  let all = false;
  root.innerHTML = `<div class="page">
    <header class="page-head"><div class="stack-sm"><h1>History</h1><p class="muted small">Every backup run, newest first. Click a run to read its log.</p></div>
      <div class="segmented" role="tablist" aria-label="Which computers">
        <button role="tab" data-all="0" aria-selected="true">This computer</button><button role="tab" data-all="1" aria-selected="false">All computers</button></div></header>
    <article class="card" id="hist"></article></div>`;
  const load = async () => {
    const el = root.querySelector("#hist");
    let runs;
    try { runs = await get(`/api/runs?limit=500${all ? "&all_computers=true" : ""}`); }
    catch (e) { el.innerHTML = `<div class="banner warning">${icon("warning")}<div class="grow">${esc(e.message)}</div></div>`; return; }
    if (!runs.length) {
      el.innerHTML = `<div class="empty">${icon("history", "lg")}<p>${store.state && store.state.drive.connected ? "No backups yet." : "Connect the backup drive to see its history."}</p></div>`;
      return;
    }
    el.innerHTML = `<div class="table-wrap"><table>
      <thead><tr><th>Started</th>${all ? "<th>Computer</th>" : ""}<th>Type</th><th>Status</th><th class="r">New</th><th class="r">Updated</th><th class="r">Unchanged</th><th class="r">Errors</th><th class="r">Copied</th><th class="r">Duration</th></tr></thead>
      <tbody>${runs.map(r => `<tr class="clickable" data-id="${r.id}" tabindex="0">
        <td class="mono">${esc(date(r.started_at))}</td>${all ? `<td>${esc(r.computer || "—")}</td>` : ""}
        <td>${r.kind === "full" ? "Full" : "Incremental"}</td><td>${runBadge(r)}</td>
        <td class="r mono">${count(r.new_count)}</td><td class="r mono">${count(r.modified_count)}</td><td class="r mono">${count(r.skipped_count)}</td>
        <td class="r mono" style="${r.error_count ? "color:var(--error)" : "color:var(--text-2)"}">${count(r.error_count)}</td>
        <td class="r mono">${bytes(r.bytes_copied)}</td><td class="r mono muted">${r.finished_at ? esc(duration((new Date(r.finished_at) - new Date(r.started_at)) / 1000)) : "—"}</td></tr>`).join("")}
      </tbody></table></div>`;
    el.querySelectorAll("tr[data-id]").forEach(tr => {
      const open = () => openLog(runs.find(r => r.id === Number(tr.dataset.id)));
      tr.onclick = open;
      tr.onkeydown = (e) => { if (e.key === "Enter") open(); };
    });
  };
  root.querySelectorAll("[data-all]").forEach(b => (b.onclick = () => {
    all = b.dataset.all === "1";
    root.querySelectorAll("[data-all]").forEach(x => x.setAttribute("aria-selected", x === b));
    load();
  }));
  load();
  return on((what) => { if (what === "state" && store.job && store.job.done) load(); });
}

/** Side drawer with one run's log; "Errors only" filter. */
export async function openLog(run) {
  if (!run) return;
  let text;
  try { text = await get(`/api/runs/${run.id}/log`); } catch (e) { return toast(e.message, "error"); }
  const lines = String(text).split("\n");
  const render = (errorsOnly) => lines
    .filter(l => !errorsOnly || /\b(ERROR|WARN)\b/.test(l))
    .map(l => /\bERROR\b/.test(l) ? `<span class="err">${esc(l)}</span>` : /\bWARN\b/.test(l) ? `<span class="warn">${esc(l)}</span>` : esc(l))
    .join("\n");
  const nErr = lines.filter(l => /\bERROR\b/.test(l)).length;
  const m = modal({
    title: `Run ${run.id} log`, drawer: true,
    subtitle: run.started_at ? `${esc(date(run.started_at))}${run.computer ? " · " + esc(run.computer) : ""}` : "",
    body: `<div class="spread"><label class="row small"><input type="checkbox" class="check" id="log-err"> Errors and warnings only (${count(nErr)} errors)</label></div>
      <pre class="log selectable" id="log-pre"></pre>`,
  });
  const pre = m.body.querySelector("#log-pre");
  pre.innerHTML = render(false);
  m.body.style.flex = "1";
  m.body.querySelector("#log-err").onchange = (e) => { pre.innerHTML = render(e.target.checked); };
}
