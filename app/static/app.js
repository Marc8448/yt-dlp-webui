"use strict";

const $ = (sel) => document.querySelector(sel);
const state = { jobs: [], files: [], presets: [], tab: "queue", previewSeq: 0, filesLoaded: false, retention: 0 };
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
  box.replaceChildren(el("span", { text: "Reading video information…" }));
  try {
    const qs = new URLSearchParams({ url, playlist: $("#playlist").checked });
    const info = await api(`api/info?${qs}`);
    if (seq !== state.previewSeq) return;
    currentPreview = info;
    const meta = [info.uploader, info.duration ? fmtDuration(info.duration) : "",
      info.is_playlist ? `Playlist · ${info.playlist_count ?? "?"} items` : "", info.is_live ? "LIVE" : "",
      info.extractor && info.extractor !== "Youtube" ? info.extractor : ""].filter(Boolean).join(" · ");
    const img = safeUrl(info.thumbnail) ? el("img", { src: info.thumbnail, alt: "", loading: "lazy", referrerpolicy: "no-referrer" }) : "";
    box.className = "preview";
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

function renderJob(job) {
  const node = $("#job-tpl").content.firstElementChild.cloneNode(true);
  const shown = job.expired ? "expired" : job.status;
  node.classList.add(shown);
  node.dataset.id = job.id;
  const thumb = node.querySelector(".thumb");
  if (safeUrl(job.thumbnail)) thumb.append(el("img", { src: job.thumbnail, alt: "", loading: "lazy", referrerpolicy: "no-referrer" }));
  const title = node.querySelector(".title");
  title.textContent = job.title || job.url;
  if (safeUrl(job.url)) title.href = job.url;
  title.title = job.title || job.url;
  const status = node.querySelector(".status");
  status.textContent = STATUS_LABEL[shown] || shown;
  status.classList.add(shown);

  const parts = [presetLabel(job.preset)];
  if (job.playlist) parts.push("playlist");
  if (job.item_count) parts.push(`item ${job.item_index ?? "?"}/${job.item_count}`);
  if (job.status === "running") {
    parts.push(`${job.progress.toFixed(1)}%`);
    if (job.total_bytes) parts.push(`${fmtBytes(job.downloaded_bytes)} / ${fmtBytes(job.total_bytes)}`);
    if (job.speed) parts.push(`${fmtBytes(job.speed)}/s`);
    if (job.eta != null) parts.push(`ETA ${fmtDuration(job.eta)}`);
  } else if (job.status === "processing") {
    parts.push(job.stage || "Processing");
  } else {
    parts.push(fmtTime(job.finished || job.created));
  }
  node.querySelector(".meta").textContent = parts.filter(Boolean).join(" · ");
  node.querySelector(".fill").style.width = `${job.status === "queued" ? 0 : job.progress}%`;

  const msg = node.querySelector(".msg");
  if (job.error) { msg.textContent = job.error; msg.classList.add("err"); }
  else if (job.warning) { msg.textContent = job.warning; msg.classList.add("warn"); }
  else if (job.status === "running" && job.stage && job.stage !== "Downloading") { msg.textContent = job.stage; }
  else if (job.expired) {
    msg.textContent = state.retention ? `File deleted automatically after ${state.retention} min` : "File no longer available";
  } else if (job.status === "done" && job.available.length) {
    const left = state.retention && job.finished ? ` (${fmtRemaining(job.finished + state.retention * 60)})` : "";
    if (job.available.length === 1) {
      msg.append(el("a", { href: fileUrl(job.available[0]), text: `⬇ ${job.available[0].split("/").pop()}` }), left);
    } else {
      msg.textContent = `${job.available.length} files saved${left} – see Files`;
    }
  }
  const logBox = node.querySelector(".log");
  if (job.log && job.log.length && job.status !== "done") logBox.querySelector("pre").textContent = job.log.join("\n");
  else logBox.remove();

  const actions = node.querySelector(".actions");
  if (["queued", "running", "processing"].includes(job.status)) {
    actions.append(el("button", { class: "danger", text: "Cancel", onclick: () => jobAction(job.id, "cancel") }));
  } else {
    if (job.status !== "done") actions.append(el("button", { text: "Retry", onclick: () => jobAction(job.id, "retry") }));
    actions.append(el("button", { class: "ghost", text: "Remove", title: "Remove from history (keeps files)", onclick: () => jobAction(job.id, "remove") }));
  }
  return node;
}

function renderJobs() {
  const list = $("#jobs");
  const openLogs = new Set([...list.querySelectorAll("details[open]")].map((d) => d.closest(".job").dataset.id));
  list.replaceChildren(...state.jobs.map(renderJob));
  for (const id of openLogs) list.querySelector(`.job[data-id="${id}"] details`)?.setAttribute("open", "");
  $("#jobs-empty").hidden = state.jobs.length > 0;
  const active = state.jobs.filter((j) => ["queued", "running", "processing"].includes(j.status)).length;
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
  $("#files").replaceChildren(...files.map((f) => {
    const ext = f.name.includes(".") ? f.name.split(".").pop() : "";
    return el("li", {},
      el("div", { class: "icon", text: ext.slice(0, 4) }),
      el("div", { class: "info" },
        el("div", { class: "name", text: f.name, title: f.path }),
        el("div", { class: "sub", text: [f.folder, fmtBytes(f.size), fmtTime(f.modified), fmtRemaining(f.expires)].filter(Boolean).join(" · ") })),
      el("div", { class: "actions" },
        el("a", { class: "button", href: fileUrl(f.path, true), target: "_blank", rel: "noopener", text: "Open" }),
        el("a", { class: "button", href: fileUrl(f.path), text: "Download" }),
        el("button", { class: "danger", text: "Delete", onclick: () => deleteFile(f) })));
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

loadMeta().then(() => { if (preset) schedulePreview(); });
refreshFiles();
poll();
