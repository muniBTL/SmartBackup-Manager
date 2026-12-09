// Formatting and small DOM helpers. Everything that comes from the backup (file names, paths,
// log lines) goes through esc() before it touches innerHTML.

export function esc(v) {
  return String(v ?? "").replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

export function bytes(n) {
  n = Number(n) || 0;
  const units = ["B", "KB", "MB", "GB", "TB"];
  let i = 0;
  while (Math.abs(n) >= 1000 && i < units.length - 1) { n /= 1000; i++; }
  return i === 0 ? `${n} B` : `${n.toFixed(n >= 100 ? 0 : 1)} ${units[i]}`;
}

export const count = (n) => Number(n || 0).toLocaleString();

export function plural(n, one, many) { return `${count(n)} ${n === 1 ? one : (many || one + "s")}`; }

export function date(iso) {
  if (!iso) return "—";
  const d = new Date(iso);
  return d.toLocaleString(undefined, { day: "numeric", month: "short", year: "numeric", hour: "2-digit", minute: "2-digit" });
}

export function dateNs(ns) {
  if (!ns) return "—";
  return new Date(Number(ns) / 1e6).toLocaleString(undefined, { day: "numeric", month: "short", year: "numeric", hour: "2-digit", minute: "2-digit" });
}

export function ago(iso) {
  if (!iso) return "never";
  const s = (Date.now() - new Date(iso).getTime()) / 1000;
  if (s < 60) return "just now";
  if (s < 3600) return `${Math.round(s / 60)} min ago`;
  if (s < 86400) return `${Math.round(s / 3600)} h ago`;
  if (s < 86400 * 2) return "yesterday";
  return `${Math.round(s / 86400)} days ago`;
}

export function duration(sec) {
  sec = Math.max(0, Math.round(sec));
  if (sec < 60) return `${sec}s`;
  if (sec < 3600) return `${Math.floor(sec / 60)} min ${sec % 60 ? (sec % 60) + "s" : ""}`.trim();
  return `${Math.floor(sec / 3600)} h ${Math.round((sec % 3600) / 60)} min`;
}

/** Version folder name "2026-12-08_201500" -> readable date. */
export function versionLabel(v) {
  const m = /^(\d{4})-(\d{2})-(\d{2})_(\d{2})(\d{2})(\d{2})/.exec(v || "");
  if (!m) return v;
  return new Date(+m[1], +m[2] - 1, +m[3], +m[4], +m[5], +m[6])
    .toLocaleString(undefined, { day: "numeric", month: "short", year: "numeric", hour: "2-digit", minute: "2-digit" });
}

export const icon = (name, cls = "") => `<span class="icon ${cls}" aria-hidden="true">${name}</span>`;

export function badge(kind, text) { return `<span class="badge ${kind}" role="status">${esc(text)}</span>`; }

export function runBadge(run) {
  if (!run) return badge("", "No backup yet");
  const map = { completed: run.error_count ? ["warning", "Completed with errors"] : ["success", "Completed"],
                running: ["info", "Running"], cancelled: ["", "Stopped"], failed: ["error", "Failed"],
                interrupted: ["warning", "Interrupted"] };
  const [k, t] = map[run.status] || ["", run.status];
  return badge(k, t);
}

const EXT = {
  image: ["jpg", "jpeg", "png", "gif", "webp", "heic", "bmp", "svg", "tif", "tiff", "avif"],
  video: ["mp4", "mov", "m4v", "webm"],
  audio: ["mp3", "m4a", "wav", "aac", "flac", "ogg"],
  pdf: ["pdf"],
  text: ["txt", "md", "csv", "json", "log", "xml", "html", "css", "js", "ts", "py", "sh", "yml", "yaml", "ini", "cfg", "toml", "sql", "rtf", "tsv"],
};

export function kindOf(name) {
  const ext = (name.split(".").pop() || "").toLowerCase();
  for (const [k, list] of Object.entries(EXT)) if (list.includes(ext)) return k;
  return "other";
}

export function fileIcon(name) {
  return { image: "image", video: "movie", audio: "movie", pdf: "picture_as_pdf", text: "description" }[kindOf(name)] || "description";
}

/** Create an element from an HTML string (single root). */
export function h(html) {
  const t = document.createElement("template");
  t.innerHTML = html.trim();
  return t.content.firstElementChild;
}

export function debounce(fn, ms) {
  let t;
  return (...a) => { clearTimeout(t); t = setTimeout(() => fn(...a), ms); };
}
