"use strict";

const $ = (sel) => document.querySelector(sel);
const state = { authMode: "", jobs: [], files: [], presets: [], tab: "queue", previewSeq: 0, filesLoaded: false, retention: 0 };
const STATUS_LABEL = {
  queued: "Queued", running: "Downloading", processing: "Processing", done: "Done",
  error: "Failed", cancelled: "Cancelled", interrupted: "Interrupted", expired: "Expired",
};

// ------------------------------------------------------------------ helpers
async function api(path, opts = {}) {
  const res = await fetch(path, {
    headers: opts.body ? { "Content-Type": "application/json" } : {},
    ...opts,
    body: opts.body ? JSON.stringify(opts.body) : undefined,
  });
  let data = null;
  try { data = await res.json(); } catch { /* empty body */ }
  if (res.status === 401 && state.authMode === "password") {
    location.replace("login");
    throw new Error("Not logged in");
  }
  if (!res.ok) {
    let msg = data && data.detail;
    if (Array.isArray(msg)) msg = msg.map((d) => d.msg.replace(/^Value error, /, "")).join("; ");
    throw new Error(msg || `${res.status} ${res.statusText}`);
  }
  return data;
}

function fmtBytes(n) {
  if (n == null || isNaN(n)) return "";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let i = 0;
  while (n >= 1024 && i < units.length - 1) { n /= 1024; i++; }
  return `${n.toFixed(n >= 100 || i === 0 ? 0 : 1)} ${units[i]}`;
}
function fmtDuration(s) {
  if (s == null) return "";
  s = Math.round(s);
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), sec = s % 60;
  return h ? `${h}:${String(m).padStart(2, "0")}:${String(sec).padStart(2, "0")}` : `${m}:${String(sec).padStart(2, "0")}`;
}
function fmtTime(ts) {
  if (!ts) return "";
  const d = new Date(ts * 1000);
  const today = new Date().toDateString() === d.toDateString();
  return today ? d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })
    : d.toLocaleDateString([], { day: "2-digit", month: "short" }) + " " + d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
}
function fmtRemaining(expires) {
  if (!expires) return "";
  const min = Math.ceil((expires * 1000 - Date.now()) / 60000);
  return min <= 1 ? "deleted in <1 min" : `deleted in ${min} min`;
}
function safeUrl(u) { return /^https?:\/\//i.test(u || "") ? u : ""; }
function el(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(props)) {
    if (k === "class") node.className = v;
    else if (k === "text") node.textContent = v;
    else if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
    else node.setAttribute(k, v);
  }
  node.append(...children);
  return node;
}
let toastTimer;
function toast(msg, isError = false) {
  const t = $("#toast");
  t.textContent = msg;
  t.className = "toast" + (isError ? " err" : "");
  t.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { t.hidden = true; }, isError ? 6000 : 3000);
}
function fileUrl(path, inline = false) {
  return `api/files/download?path=${encodeURIComponent(path)}${inline ? "&inline=true" : ""}`;
}

// ------------------------------------------------------------------ account
async function loadAccount() {
  try {
    const me = await api("api/me");
    state.authMode = me.mode;
    if (me.mode === "password" && !me.authenticated) { location.replace("login"); return; }
    const canLogout = me.mode === "password" || (me.mode === "proxy" && me.logout_url);
    $("#account").hidden = !(canLogout || me.user);
    $("#account-user").textContent = me.user || "";
    $("#logout").hidden = !canLogout;
    $("#logout").onclick = async () => {
      if (me.mode === "password") {
        try { await api("api/logout", { method: "POST" }); } catch { /* ignore */ }
        location.replace("login");
      } else {
        location.href = me.logout_url;
      }
    };
  } catch { /* older server or network error: no account box */ }
}

// ------------------------------------------------------------------ meta
async function loadMeta() {
  try {
    const meta = await api("api/meta");
    if (!state.presets.length) {
      state.presets = meta.presets;
      const sel = $("#preset");
      const saved = localStorage.getItem("preset");
      sel.replaceChildren(...meta.presets.map((p) => el("option", { value: p.id, text: p.label })));
      sel.value = meta.presets.some((p) => p.id === saved) ? saved : meta.default_preset;
      updateSubsVisibility();
    }
    $("#versions").textContent = `yt-dlp ${meta.ytdlp_version} · WebUI ${meta.version}${meta.cookies ? " · cookies loaded" : ""}`;
    state.retention = meta.retention_minutes;
    const parts = [];
    if (meta.storage.limit) parts.push(`${fmtBytes(meta.storage.used)} of ${fmtBytes(meta.storage.limit)} used`);
    else parts.push(`${fmtBytes(meta.disk.free)} free`);
    if (meta.retention_minutes) parts.push(`files are kept ${meta.retention_minutes} min`);
    $("#disk").textContent = parts.join(" · ");
  } catch (e) {
    toast(`Could not load settings: ${e.message}`, true);
  }
}
function updateSubsVisibility() {
  const p = state.presets.find((x) => x.id === $("#preset").value);
  $("#subs-wrap").hidden = !p || p.kind !== "video";
}

// ------------------------------------------------------------------ preview
let previewTimer;
let currentPreview = null;
function schedulePreview() {
  clearTimeout(previewTimer);
  currentPreview = null;
  const url = $("#url").value.trim();
  const box = $("#preview");
  if (!/^https?:\/\/\S+\.\S+/i.test(url)) { box.hidden = true; return; }
  previewTimer = setTimeout(() => loadPreview(url), 500);
}
async function loadPreview(url) {
  const seq = ++state.previewSeq;
  const box = $("#preview");
  box.hidden = false;
  box.className = "preview loading";
  box.replaceChildren(
    el("div", { class: "skeleton thumb-skel" }),
    el("div", { class: "skel-lines" },
      el("div", { class: "skeleton line" }), el("div", { class: "skeleton line short" }),
      el("div", { class: "hint", text: "Reading video information…" })));
  try {
    const qs = new URLSearchParams({ url, playlist: $("#playlist").checked });
    const info = await api(`api/info?${qs}`);
    if (seq !== state.previewSeq) return;
    currentPreview = info;
    const meta = [info.uploader, info.duration ? fmtDuration(info.duration) : "",
      info.is_playlist ? `Playlist · ${info.playlist_count ?? "?"} items` : "", info.is_live ? "LIVE" : "",
      info.extractor && info.extractor !== "Youtube" ? info.extractor : ""].filter(Boolean).join(" · ");
    const img = safeUrl(info.thumbnail) ? el("img", { src: info.thumbnail, alt: "", referrerpolicy: "no-referrer" }) : "";
    if (img) img.addEventListener("load", () => img.classList.add("loaded"), { once: true });
    box.className = "preview ready";
    box.replaceChildren(img, el("div", {}, el("div", { class: "p-title", text: info.title }), el("div", { class: "p-meta", text: meta })));
    if (info.is_playlist && !$("#playlist").checked) {
      box.querySelector(".p-meta").textContent += " – tick “Whole playlist” to download all items";
    }
  } catch (e) {
    if (seq !== state.previewSeq) return;
    box.className = "preview error";
    box.replaceChildren(el("span", { text: e.message }));
  }
}

// ------------------------------------------------------------------ jobs
async function submitJob(ev) {
  ev.preventDefault();
  const url = $("#url").value.trim();
  if (!url) return;
  const btn = $("#submit");
  btn.disabled = true;
  try {
    const preset = $("#preset").value;
    localStorage.setItem("preset", preset);
    await api("api/jobs", {
      method: "POST",
      body: {
        url, preset,
        playlist: $("#playlist").checked,
        subtitles: $("#subtitles").checked && !$("#subs-wrap").hidden,
        title: currentPreview?.title || "",
        thumbnail: currentPreview?.thumbnail || "",
      },
    });
    $("#url").value = "";
    $("#preview").hidden = true;
    $("#submit").classList.add("sent");
    setTimeout(() => $("#submit").classList.remove("sent"), 600);
    state.previewSeq++;
    currentPreview = null;
    toast("Added to the queue");
    switchTab("queue");
    await refreshJobs();
  } catch (e) {
    toast(e.message, true);
  } finally {
    btn.disabled = false;
  }
}

async function jobAction(id, action) {
  try {
    if (action === "remove") await api(`api/jobs/${id}`, { method: "DELETE" });
    else await api(`api/jobs/${id}/${action}`, { method: "POST" });
    await refreshJobs();
  } catch (e) { toast(e.message, true); }
}

function presetLabel(id) { return state.presets.find((p) => p.id === id)?.label || id; }

const ICONS = {
  download: "M12 3v12m0 0 5-5m-5 5-5-5M5 21h14",
  retry: "M4 4v6h6M20 20v-6h-6M5.5 15a7 7 0 0 0 12.4 2M18.5 9A7 7 0 0 0 6.1 7",
  close: "M6 6l12 12M18 6 6 18",
  folder: "M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z",
  trash: "M4 7h16M10 11v6m4-6v6M6 7l1 13h10l1-13M9 7V4h6v3",
};
function icon(name) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("aria-hidden", "true");
  svg.classList.add("icon-svg");
  const path = document.createElementNS("http://www.w3.org/2000/svg", "path");
  path.setAttribute("d", ICONS[name]);
  svg.append(path);
  return svg;
}
function button(label, iconName, cls, onclick, title) {
  const b = el("button", { class: cls, type: "button", onclick }, icon(iconName), el("span", { text: label }));
  if (title) b.title = title;
  return b;
}
function linkButton(label, iconName, cls, href) {
  return el("a", { class: `btn ${cls}`, href, download: "" }, icon(iconName), el("span", { text: label }));
}

const ACTIVE = ["queued", "running", "processing"];

function jobMeta(job) {
  const parts = [presetLabel(job.preset)];
  if (job.playlist) parts.push("playlist");
  if (job.item_count) parts.push(`item ${job.item_index ?? "?"}/${job.item_count}`);
  if (job.status === "running" && (job.progress > 0 || job.total_bytes)) {
    parts.push(`${job.progress.toFixed(0)}%`);
    if (job.total_bytes) parts.push(`${fmtBytes(job.downloaded_bytes)} / ${fmtBytes(job.total_bytes)}`);
    if (job.speed) parts.push(`${fmtBytes(job.speed)}/s`);
    if (job.eta != null) parts.push(`${fmtDuration(job.eta)} left`);
  } else if (job.status === "running") {
    parts.push("Starting…");
  } else if (job.status === "processing") {
    parts.push(job.stage || "Processing");
  } else if (job.status === "queued") {
    parts.push("Waiting for a free slot…");
  } else {
    parts.push(fmtTime(job.finished || job.created));
  }
  return parts.filter(Boolean).join(" · ");
}

function jobMessage(job) {
  if (job.error) return ["err", job.error];
  if (job.warning) return ["warn", job.warning];
  if (job.status === "running" && job.stage && job.stage !== "Downloading") return ["", job.stage];
  if (job.expired) return ["", state.retention ? `File deleted automatically after ${state.retention} min` : "File no longer available"];
  if (job.status === "done" && job.available.length) {
    const left = state.retention && job.finished ? fmtRemaining(job.finished + state.retention * 60) : "";
    const what = job.available.length === 1 ? job.available[0].split("/").pop() : `${job.available.length} files`;
    return ["ok", [what, left].filter(Boolean).join(" · ")];
  }
  return ["", ""];
}

function buildActions(job, shown) {
  const out = [];
  if (ACTIVE.includes(job.status)) {
    out.push(button("Cancel", "close", "danger", () => jobAction(job.id, "cancel")));
    return out;
  }
  if (shown === "done" && job.available.length === 1) {
    out.push(linkButton("Download", "download", "primary", fileUrl(job.available[0])));
  } else if (shown === "done" && job.available.length > 1) {
    out.push(button("Show files", "folder", "primary", () => {
      $("#filter").value = job.available[0].split("/")[0];
      switchTab("files");
    }));
  }
  if (["error", "cancelled", "interrupted"].includes(job.status)) {
    out.push(button("Retry", "retry", "", () => jobAction(job.id, "retry")));
  }
  out.push(button("Remove", "trash", "ghost", () => removeJob(job.id), "Remove from the list (the file stays until it expires)"));
  return out;
}

function createJobNode(job) {
  const node = $("#job-tpl").content.firstElementChild.cloneNode(true);
  node.dataset.id = job.id;
  node.classList.add("entering");
  node.addEventListener("animationend", () => node.classList.remove("entering"), { once: true });
  return node;
}

function updateJobNode(node, job) {
  const shown = job.expired ? "expired" : job.status;
  for (const s of [...Object.keys(STATUS_LABEL)]) node.classList.toggle(s, s === shown);

  const thumb = node.querySelector(".thumb");
  if (safeUrl(job.thumbnail) && !thumb.querySelector("img")) {
    const img = el("img", { src: job.thumbnail, alt: "", loading: "lazy", referrerpolicy: "no-referrer" });
    img.addEventListener("load", () => img.classList.add("loaded"), { once: true });
    thumb.append(img);
  }

  const title = node.querySelector(".title");
  const titleText = job.title || job.url;
  if (title.textContent !== titleText) { title.textContent = titleText; title.title = titleText; }
  if (safeUrl(job.url)) title.href = job.url;

  const status = node.querySelector(".status");
  const label = STATUS_LABEL[shown] || shown;
  if (status.textContent !== label) {
    status.textContent = label;
    status.className = `status ${shown}`;
  }

  node.querySelector(".meta").textContent = jobMeta(job);

  // Progress bar: real width while bytes flow, an indeterminate sweep while waiting/processing.
  const bar = node.querySelector(".bar");
  const fill = node.querySelector(".fill");
  const knownProgress = job.status === "running" && (job.progress > 0 || job.total_bytes);
  const indeterminate = job.status === "queued" || job.status === "processing" || (job.status === "running" && !knownProgress);
  bar.classList.toggle("indeterminate", indeterminate);
  bar.classList.toggle("active", job.status === "running" && !indeterminate);
  let width = 0;
  if (job.status === "running" && knownProgress) width = job.progress;
  else if (job.status === "done" || job.status === "processing") width = 100;
  else if (!ACTIVE.includes(job.status)) width = job.progress;
  // A new stream/playlist item starts at 0 again: jump back instantly instead of sliding backwards.
  const prev = parseFloat(node.dataset.width || "0");
  if (!indeterminate && width < prev - 1) {
    fill.style.transition = "none";
    fill.style.width = `${width}%`;
    void fill.offsetWidth; // apply before re-enabling the transition
    fill.style.transition = "";
  } else {
    fill.style.width = indeterminate ? "" : `${width}%`;
  }
  node.dataset.width = indeterminate ? "0" : String(width);

  const [kind, text] = jobMessage(job);
  const msg = node.querySelector(".msg");
  if (msg.textContent !== text) msg.textContent = text;
  msg.className = `msg ${kind}`;

  const logBox = node.querySelector(".log");
  const showLog = job.log && job.log.length && job.status !== "done";
  logBox.hidden = !showLog;
  if (showLog) {
    const txt = job.log.join("\n");
    const pre = logBox.querySelector("pre");
    if (pre.textContent !== txt) pre.textContent = txt;
  }

  // Rebuild buttons only when something relevant changed, so hover/focus is not lost every second.
  const sig = `${shown}|${job.available.join("|")}`;
  if (node.dataset.sig !== sig) {
    node.dataset.sig = sig;
    node.querySelector(".actions").replaceChildren(...buildActions(job, shown));
  }
}

function removeJob(id) {
  const node = $(`#jobs .job[data-id="${id}"]`);
  if (node) node.classList.add("leaving");
  setTimeout(() => jobAction(id, "remove"), 180);
}

function renderJobs() {
  const list = $("#jobs");
  const existing = new Map([...list.children].map((n) => [n.dataset.id, n]));
  const wanted = new Set(state.jobs.map((j) => j.id));

  for (const [id, node] of existing) {
    if (!wanted.has(id) && !node.classList.contains("gone")) {
      node.classList.add("leaving", "gone");
      setTimeout(() => node.remove(), 250);
    }
  }
  let cursor = list.firstElementChild;
  for (const job of state.jobs) {
    let node = existing.get(job.id);
    if (!node) node = createJobNode(job);
    updateJobNode(node, job);
    while (cursor && cursor.classList.contains("gone")) cursor = cursor.nextElementSibling;
    if (node !== cursor) list.insertBefore(node, cursor);
    else cursor = cursor.nextElementSibling;
  }

  $("#jobs-empty").hidden = state.jobs.length > 0;
  const active = state.jobs.filter((j) => ACTIVE.includes(j.status)).length;
  const badge = $("#active-count");
  badge.textContent = active;
  badge.hidden = active === 0;
  document.title = active ? `(${active}) yt-dlp WebUI` : "yt-dlp WebUI";
}

let lastDoneCount = -1;
async function refreshJobs() {
  try {
    state.jobs = await api("api/jobs");
    renderJobs();
    const done = state.jobs.filter((j) => j.status === "done").length;
    if (lastDoneCount !== -1 && done !== lastDoneCount) { refreshFiles(); loadMeta(); }
    lastDoneCount = done;
  } catch (e) { /* keep last state; next poll retries */ }
}

// ------------------------------------------------------------------ files
async function refreshFiles() {
  try {
    state.files = await api("api/files");
    state.filesLoaded = true;
    renderFiles();
  } catch (e) { toast(`Could not load files: ${e.message}`, true); }
}

function renderFiles() {
  const q = $("#filter").value.trim().toLowerCase();
  const files = q ? state.files.filter((f) => f.path.toLowerCase().includes(q)) : state.files;
  const seen = state.seenFiles || (state.seenFiles = new Set());
  const firstRender = !state.filesRendered;
  state.filesRendered = true;
  $("#files").replaceChildren(...files.map((f) => {
    const ext = f.name.includes(".") ? f.name.split(".").pop() : "";
    const isNew = !seen.has(f.path) && !firstRender;
    seen.add(f.path);
    return el("li", { class: isNew ? "entering" : "" },
      el("div", { class: "icon", text: ext.slice(0, 4) }),
      el("div", { class: "info" },
        el("div", { class: "name", text: f.name, title: f.path }),
        el("div", { class: "sub", text: [f.folder, fmtBytes(f.size), fmtTime(f.modified), fmtRemaining(f.expires)].filter(Boolean).join(" · ") })),
      el("div", { class: "actions" },
        el("a", { class: "btn ghost", href: fileUrl(f.path, true), target: "_blank", rel: "noopener", text: "Open" }),
        linkButton("Download", "download", "primary", fileUrl(f.path)),
        button("Delete", "trash", "danger icon-only", () => deleteFile(f), "Delete from the server")));
  }));
  $("#files-empty").hidden = files.length > 0;
  $("#files-empty").textContent = state.files.length ? "No files match the filter." : "No files yet.";
  const badge = $("#file-count");
  badge.textContent = state.files.length;
  badge.hidden = state.files.length === 0;
}

async function deleteFile(f) {
  if (!confirm(`Delete "${f.name}" from the server?`)) return;
  try {
    await api(`api/files?path=${encodeURIComponent(f.path)}`, { method: "DELETE" });
    toast("File deleted");
    await refreshFiles();
    loadMeta();
  } catch (e) { toast(e.message, true); }
}

// ------------------------------------------------------------------ tabs & polling
function switchTab(tab) {
  state.tab = tab;
  document.querySelectorAll(".tab").forEach((b) => b.classList.toggle("active", b.dataset.tab === tab));
  $("#tab-queue").hidden = tab !== "queue";
  $("#tab-files").hidden = tab !== "files";
  if (tab === "files") refreshFiles();
}

async function poll() {
  if (!document.hidden) await refreshJobs();
  const busy = state.jobs.some((j) => ["queued", "running", "processing"].includes(j.status));
  setTimeout(poll, busy ? 1000 : 4000);
}

// Keep countdowns and the file list fresh (the server deletes expired files every minute).
setInterval(() => {
  if (document.hidden) return;
  if (state.tab === "files") refreshFiles(); else renderFiles();
  loadMeta();
}, 30000);

// ------------------------------------------------------------------ wiring
$("#add-form").addEventListener("submit", submitJob);
$("#url").addEventListener("input", schedulePreview);
$("#playlist").addEventListener("change", () => { if ($("#url").value.trim()) schedulePreview(); });
$("#preset").addEventListener("change", updateSubsVisibility);
$("#filter").addEventListener("input", renderFiles);
$("#clear").addEventListener("click", async () => {
  try { await api("api/jobs/clear", { method: "POST" }); await refreshJobs(); } catch (e) { toast(e.message, true); }
});
document.querySelectorAll(".tab").forEach((b) => b.addEventListener("click", () => switchTab(b.dataset.tab)));
$("#paste").addEventListener("click", async () => {
  try {
    const text = await navigator.clipboard.readText();
    $("#url").value = text.trim();
    schedulePreview();
  } catch { toast("Clipboard not available – paste with Ctrl+V", true); }
});
if (!navigator.clipboard?.readText) $("#paste").hidden = true;
document.addEventListener("visibilitychange", () => { if (!document.hidden) refreshJobs(); });

// Share-target style deep link: /?url=https://...
const preset = new URLSearchParams(location.search).get("url");
if (preset) { $("#url").value = preset; history.replaceState(null, "", location.pathname); }

loadAccount();
loadMeta().then(() => { if (preset) schedulePreview(); });
refreshFiles();
poll();