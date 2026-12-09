// Talks to the local server. The token arrives once in the URL (?token=...) and is removed from
// the address bar. It is kept in localStorage so new tabs work too; each app start makes a new
// token, so an old one simply stops working and the "open from the app" screen appears.
const params = new URLSearchParams(location.search);
if (params.get("token")) {
  localStorage.setItem("sbm-token", params.get("token"));
  history.replaceState(null, "", location.pathname + (location.hash || "#/dashboard"));
}
const TOKEN = localStorage.getItem("sbm-token") || "";

let locked = false;
export const isLocked = () => locked;
/** The page has no valid token: replace the app with an explanation instead of repeated errors. */
function showLocked() {
  if (locked) return;
  locked = true;
  localStorage.removeItem("sbm-token");
  document.body.innerHTML = `<main class="locked" role="alert">
    <div class="card locked-card">
      <h1>Open Smart Backup from the app</h1>
      <p>For your safety, this page only works when opened by Smart Backup Manager. This address has
      no access key, or its key is from an earlier session.</p>
      <ul>
        <li>Open the <strong>Smart Backup Manager</strong> app. Its window opens automatically.</li>
        <li>If you started it with <code>--no-window</code>, use the full link it printed, which ends in <code>?token=…</code>.</li>
      </ul>
    </div></main>`;
}

export class ApiError extends Error {
  constructor(status, message) { super(message); this.status = status; }
}

export async function api(method, path, body) {
  const opts = { method, headers: { "X-SBM-Token": TOKEN } };
  if (body !== undefined) {
    opts.headers["Content-Type"] = "application/json";
    opts.body = JSON.stringify(body);
  }
  let res;
  try {
    res = await fetch(path, opts);
  } catch (e) {
    throw new ApiError(0, "Smart Backup Manager is not responding. Restart the app.");
  }
  const type = res.headers.get("content-type") || "";
  const data = type.includes("application/json") ? await res.json() : await res.text();
  if (res.status === 401) {
    showLocked();
    throw new ApiError(401, "Not authorised");
  }
  if (!res.ok) {
    const msg = typeof data === "object" && data && data.detail
      ? (Array.isArray(data.detail) ? data.detail.map(d => d.msg).join("; ") : data.detail)
      : `Request failed (${res.status})`;
    throw new ApiError(res.status, msg);
  }
  return data;
}

export const get = (p) => api("GET", p);
export const post = (p, b) => api("POST", p, b === undefined ? {} : b);
export const put = (p, b) => api("PUT", p, b);
export const del = (p) => api("DELETE", p);

/** URL for <img>/<video>/<embed>, which cannot send headers: the token rides in the query. */
export function fileUrl(sourceId, path, version, download = false) {
  const q = new URLSearchParams({ source_id: sourceId, path, token: TOKEN });
  if (version) q.set("version", version);
  if (download) q.set("download", "true");
  return `/api/file?${q}`;
}

/** Live progress. Reconnects by itself; calls onEvent(event) for every message. */
export function listen(onEvent, onStatus) {
  let es;
  const open = () => {
    es = new EventSource(`/api/events?token=${encodeURIComponent(TOKEN)}`);
    es.onopen = () => onStatus && onStatus(true);
    es.onmessage = (m) => { try { onEvent(JSON.parse(m.data)); } catch (_) { /* ignore bad frame */ } };
    es.onerror = () => { onStatus && onStatus(false); };
  };
  open();
  return () => es && es.close();
}

/** Native folder picker when running in the app window; null in a plain browser. */
export function nativePicker() {
  return window.pywebview && window.pywebview.api && window.pywebview.api.pick_folder
    ? (start) => window.pywebview.api.pick_folder(start || "")
    : null;
}
