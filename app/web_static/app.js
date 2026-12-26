/* agent-console web UI — vanilla JS, без CDN */
"use strict";

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

function esc(value) {
  return String(value === undefined || value === null ? "" : value)
    .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
}

function fmtTime(ts) {
  if (!ts) return "";
  let d;
  if (typeof ts === "number") {
    d = new Date(ts < 1e12 ? ts * 1000 : ts);
  } else {
    d = new Date(ts);
  }
  if (isNaN(d.getTime())) return "";
  return d.toLocaleString("ru-RU", { day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit" });
}

function fmtSize(n) {
  n = Number(n || 0);
  const units = ["Б", "КБ", "МБ", "ГБ"];
  let i = 0;
  while (n >= 1024 && i < units.length - 1) { n /= 1024; i++; }
  return (i === 0 ? n : n.toFixed(1)) + " " + units[i];
}

function modelLabel(m) {
  if (!m || !m.id) return "модель не выбрана";
  let s = (m.providerID ? m.providerID + "/" : "") + m.id;
  if (m.variant && m.variant !== "default") s += " (" + m.variant + ")";
  return s;
}

const STATUS = {
  running: ["⏳", "работает", "st-running"],
  idle: ["💤", "ждёт", "st-idle"],
  error: ["⚠️", "ошибка", "st-error"],
  pending: ["🟡", "ждёт решения", "st-pending"],
};

function statusOf(s) {
  return STATUS[s.status] || STATUS.idle;
}

const state = {
  online: null,
  view: "welcome",
  sideTab: "recent",
  refreshing: false,
  recent: [],
  folder: { path: "Projects", directory: "", parent: null, crumbs: [], dirs: [], sessions: [] },
  settings: null,
  selectedId: null,
  detail: null,
  session: null,
  permissions: [],
  forms: [],
  messages: [],
  draft: { text: "", attachments: [], fragments: [] },
  draftText: "",
  draftDirty: false,
  saveTimer: null,
  saveSeq: 0,
  loadSeq: 0,
  busy: false,
  formAnswers: {},
  models: [],
  modelsDefault: null,
  modelsLoaded: false,
  modelsTarget: "session",
  newSession: { directory: "", relPath: "", title: "", model: null },
  recorder: null,
  recordingChunks: [],
  lastHeaderHash: "",
  lastMessagesHash: "",
  lastPendingHash: "",
  lastDraftHash: "",
  sseTimer: null,
  pulseSig: null,
  pulseLoading: false,
};

/* ---------- API ---------- */
async function api(method, url, opts = {}) {
  const init = { method, headers: {} };
  if (opts.json !== undefined) {
    init.headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(opts.json);
  }
  if (opts.form) init.body = opts.form;
  let resp;
  try {
    resp = await fetch(url, init);
  } catch (err) {
    setOnline(false);
    const e = new Error("Сеть недоступна");
    e.offline = true;
    throw e;
  }
  let data = null;
  const text = await resp.text();
  if (text) { try { data = JSON.parse(text); } catch (_) { data = { error: text.slice(0, 300) }; } }
  if (!resp.ok || (data && data.ok === false)) {
    const e = new Error((data && data.error) || ("HTTP " + resp.status));
    e.status = resp.status;
    e.data = data;
    if (data && data.offline) {
      e.offline = true;
      setOnline(false);
    }
    throw e;
  }
  return data || {};
}

function setOnline(online) {
  state.online = online;
  const badge = $("#onlineBadge");
  badge.textContent = online ? "Work-PC: online" : "Work-PC: offline";
  badge.className = "badge " + (online ? "badge-on" : "badge-off");
  $("#offlineBanner").hidden = !!online;
}

let toastTimer = null;
function toast(msg, isError = false) {
  const el = $("#toast");
  el.textContent = msg;
  el.className = "toast" + (isError ? " error" : "");
  el.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { el.hidden = true; }, isError ? 5000 : 2600);
}

function setComposerStatus(text) {
  $("#composerStatus").textContent = text || "";
}

/* ---------- Sidebar ---------- */
function renderSidebarTabs() {
  $$(".tabbtn").forEach(b => b.classList.toggle("active", b.dataset.tab === state.sideTab));
  $("#tabRecent").hidden = state.sideTab !== "recent";
  $("#tabProjects").hidden = state.sideTab !== "projects";
}

function renderRecent() {
  const box = $("#tabRecent");
  if (!state.recent.length) {
    box.innerHTML = `<div class="muted">Сессий пока нет.</div>`;
    return;
  }
  box.innerHTML = state.recent.map(s => {
    const [icon, label, cls] = statusOf(s);
    const draftMark = ""; // черновик может быть — не проверяем для каждой сессии
    return `<button class="sess-item ${s.id === state.selectedId && state.view === "session" ? "active" : ""}" data-sid="${esc(s.id)}">
      <span class="sess-title">${icon} ${esc(s.title)}${draftMark}</span>
      <span class="sess-meta"><span>📁 ${esc(s.folder || "—")}</span><span class="${cls}">${esc(label)}</span><span>${esc(fmtTime(s.updated))}</span></span>
    </button>`;
  }).join("");
  $$(".sess-item", box).forEach(btn => btn.addEventListener("click", () => openSession(btn.dataset.sid)));
}

function renderProjectsSidebar() {
  const box = $("#tabProjects");
  const f = state.folder;
  let html = "";
  html += `<div class="crumbs">${f.crumbs.map((c, i) =>
    `<button class="crumb" data-path="${esc(c.path)}">${i > 0 ? "/ " : ""}${esc(c.name)}</button>`).join("")}</div>`;
  html += `<div class="row" style="margin:6px 0">`;
  html += `<button class="btn small" data-path="${esc(f.parent || "")}" ${f.parent ? "" : "disabled"}>⬆ Наверх</button>`;
  html += `<button class="btn small" data-path="Projects">🏠 Projects</button>`;
  html += `<button class="btn small primary" id="sideNewSession">➕ Новая</button>`;
  html += `</div>`;
  html += `<div class="muted" style="font-size:12px;margin-bottom:6px">📁 <code>${esc(f.directory || f.path)}</code></div>`;
  if (f.dirs.length) {
    html += `<div class="dirs">` + f.dirs.map(d =>
      `<button class="dirbtn" data-path="${esc(d.path)}">📁 ${esc(d.name)}</button>`).join("") + `</div>`;
  } else {
    html += `<div class="muted" style="margin-bottom:8px">Подпапок нет.</div>`;
  }
  if (f.sessions.length) {
    html += `<div class="muted" style="font-size:12px;margin:6px 0">Сессии в папке (${f.sessions.length}):</div>`;
    html += f.sessions.map(s => {
      const [icon, label, cls] = statusOf(s);
      return `<button class="sess-item ${s.id === state.selectedId && state.view === "session" ? "active" : ""}" data-sid="${esc(s.id)}">
        <span class="sess-title">${icon} ${esc(s.title)}</span>
        <span class="sess-meta"><span class="${cls}">${esc(label)}</span><span>${esc(fmtTime(s.updated))}</span></span>
      </button>`;
    }).join("");
  } else {
    html += `<div class="muted" style="margin-top:6px">В этой папке пока нет сессий.</div>`;
  }
  box.innerHTML = html;
  $$("[data-path]", box).forEach(btn => btn.addEventListener("click", () => {
    const p = btn.dataset.path;
    if (p) openFolder(p);
  }));
  $$(".sess-item", box).forEach(btn => btn.addEventListener("click", () => openSession(btn.dataset.sid)));
  const nb = $("#sideNewSession");
  if (nb) nb.addEventListener("click", () => openNewModal());
}

/* ---------- Folder main view ---------- */
function renderFolderView() {
  const f = state.folder;
  $("#folderCrumbs").innerHTML = f.crumbs.map((c, i) =>
    `<button class="crumb" data-path="${esc(c.path)}">${i > 0 ? "/ " : ""}${esc(c.name)}</button>`).join("");
  $$("#folderCrumbs .crumb").forEach(btn => btn.addEventListener("click", () => openFolder(btn.dataset.path)));
  $("#folderDirs").innerHTML = f.dirs.length
    ? f.dirs.map(d => `<button class="dirbtn" data-path="${esc(d.path)}">📁 ${esc(d.name)}</button>`).join("")
    : `<div class="muted">Подпапок нет.</div>`;
  $$("#folderDirs .dirbtn").forEach(btn => btn.addEventListener("click", () => openFolder(btn.dataset.path)));
  const box = $("#folderSessions");
  if (!f.sessions.length) {
    box.innerHTML = `<div class="muted">В этой папке пока нет сессий.</div>`;
  } else {
    box.innerHTML = f.sessions.map(s => {
      const [icon, label, cls] = statusOf(s);
      return `<div class="session-card">
        <div><button data-sid="${esc(s.id)}">${icon} <b>${esc(s.title)}</b></button>
        <div class="sess-meta"><span class="${cls}">${esc(label)}</span><span>${esc(fmtTime(s.updated))}</span><span>${esc(modelLabel(s.model))}</span></div></div>
        <button class="btn small" data-sid="${esc(s.id)}">Открыть</button>
      </div>`;
    }).join("");
    $$("[data-sid]", box).forEach(btn => btn.addEventListener("click", () => openSession(btn.dataset.sid)));
  }
}

/* ---------- Session header ---------- */
function sessionRelDir(directory) {
  if (!directory) return "Projects";
  const d = directory.replace(/\/+$/, "");
  if (d === "Projects" || d.endsWith("/Projects")) return "Projects";
  const idx = d.indexOf("/Projects/");
  if (idx >= 0) return "Projects/" + d.slice(idx + "/Projects/".length);
  return "Projects";
}

function renderSessionHeader() {
  const s = state.session;
  if (!s) return;
  const header = $("#sessionHeader");
  const pendingCount = state.permissions.length + state.forms.length;
  const hasDraft = !!(state.draft.text || "").trim() || state.draft.attachments.length > 0;
  const hash = JSON.stringify([s.id, s.title, s.directory, s.model, s.status, s.running, pendingCount, hasDraft]);
  if (hash === state.lastHeaderHash) return;
  state.lastHeaderHash = hash;
  const [icon, label, cls] = statusOf(s);
  header.innerHTML = `
    <div class="session-head-top">
      <div>
        <h2 class="session-title">${esc(s.title)}</h2>
        <div class="session-meta">📁 <code>${esc(s.directory || "")}</code></div>
        <div class="session-meta">🧠 ${esc(modelLabel(s.model))} · <span class="${cls}">${icon} ${esc(label)}</span>${hasDraft ? " · ✍️ есть черновик" : ""}${pendingCount ? " · 🔐 ждёт решения: " + pendingCount : ""}</div>
      </div>
    </div>
    <div class="session-actions">
      <button class="btn primary" id="actWrite">✍️ Написать</button>
      ${s.running ? `<button class="btn danger" id="actStop">⏹ Остановить</button>` : ""}
      <button class="btn" id="actModel">🧠 Сменить модель</button>
      <button class="btn" id="actRefresh">🔄 Обновить</button>
      <button class="btn" id="actFolder">📁 К сессиям папки</button>
      <button class="btn" id="actHome">⬅️ К недавним</button>
    </div>`;
  $("#actWrite").addEventListener("click", () => {
    const ta = $("#draftText");
    ta.scrollIntoView({ behavior: "smooth", block: "center" });
    ta.focus();
  });
  const stop = $("#actStop");
  if (stop) stop.addEventListener("click", async () => {
    stop.disabled = true;
    try {
      const res = await api("POST", `/api/sessions/${encodeURIComponent(s.id)}/interrupt`, { json: {} });
      toast(res.interrupted ? "⏹ Остановлено" : "⏹ Ничего не выполнялось");
      await loadSession(s.id, true);
    } catch (e) { toast(e.message, true); }
    finally { stop.disabled = false; }
  });
  $("#actModel").addEventListener("click", () => openModelModal("session"));
  $("#actRefresh").addEventListener("click", () => refreshAll(true));
  $("#actFolder").addEventListener("click", () => openFolder(sessionRelDir(s.directory)));
  $("#actHome").addEventListener("click", () => { state.view = "welcome"; renderViews(); renderRecent(); });
}

/* ---------- Messages ---------- */
function renderMedia(meta) {
  if (!meta || !meta.media_id) return "";
  const isImage = String(meta.mime || "").startsWith("image/");
  const url = `/api/media/${encodeURIComponent(meta.media_id)}`;
  if (isImage) {
    return `<div class="media-item">
      <a href="${url}?download=1" rel="noopener"><img src="${url}?preview=1" alt="${esc(meta.name || "image")}" loading="lazy"></a>
      <a class="media-link" href="${url}?download=1">📎 ${esc(meta.name || "файл")} · скачать оригинал</a>
    </div>`;
  }
  return `<div class="media-item"><a class="media-link" href="${url}?download=1">📎 ${esc(meta.name || "файл")} · скачать</a></div>`;
}

function renderMessages(forceScroll = false) {
  const box = $("#messagesArea");
  const hash = JSON.stringify(state.messages);
  if (hash === state.lastMessagesHash) return;
  state.lastMessagesHash = hash;
  if (!state.messages.length) {
    box.innerHTML = `<div class="card muted">Пока нет сообщений. Напиши промпт внизу.</div>`;
    return;
  }
  const html = state.messages.map(m => {
    if (m.role === "user") {
      const files = (m.files || []).map(f => `📎 ${esc(f.name)}`).join(", ");
      return `<div class="msg msg-user">
        <div class="msg-head"><span>🧑 Пользователь</span><span>${esc(fmtTime(m.time))}</span></div>
        ${m.text ? `<div class="msg-text">${esc(m.text)}</div>` : ""}
        ${files ? `<div class="muted" style="margin-top:6px">${files}</div>` : ""}
      </div>`;
    }
    const blocks = (m.blocks || []).map(b => {
      if (b.type === "text") return `<div class="msg-text">${esc(b.text)}</div>`;
      if (b.type === "tool") {
        const files = (b.files || []).map(renderMedia).join("");
        const summary = b.summary ? esc(b.summary) : "";
        const output = b.output ? `<div class="tool-body">${esc(b.output)}</div>` : "";
        const status = b.status === "error" ? "⚠️ " : "🔧 ";
        return `<details class="tool"><summary>${status}${esc(b.name || "tool")}${summary ? " · " + summary : ""}${b.status ? " [" + esc(b.status) + "]" : ""}</summary>${output}${files ? `<div class="msg-media">${files}</div>` : ""}</details>`;
      }
      return "";
    }).join("");
    const extra = m.error ? `<div class="error">⚠️ ${esc(m.error)}</div>` : "";
    return `<div class="msg">
      <div class="msg-head"><span>🤖 Ассистент</span><span>${esc(fmtTime(m.time))}${m.model && m.model.id ? " · " + esc(m.model.id) : ""}</span></div>
      ${blocks}${extra}
    </div>`;
  }).join("");
  box.innerHTML = html;
  if (forceScroll) setTimeout(() => box.lastElementChild?.scrollIntoView({ block: "end" }), 50);
}

/* ---------- Pending permissions / forms ---------- */
function fieldVisible(field, answers) {
  for (const cond of (field.when || [])) {
    if (!cond || typeof cond !== "object") continue;
    const key = cond.key;
    const op = cond.op || "eq";
    const wanted = cond.value;
    const present = Object.prototype.hasOwnProperty.call(answers, key);
    const actual = answers[key];
    let eq;
    if (typeof actual === "boolean" || typeof wanted === "boolean") eq = present && actual === wanted;
    else if (actual !== null && actual !== undefined && !isNaN(Number(actual)) && !isNaN(Number(wanted)) && String(actual).trim() !== "" && String(wanted).trim() !== "") eq = Number(actual) === Number(wanted);
    else eq = present && String(actual) === String(wanted);
    if (op === "eq" && !eq) return false;
    if (op === "neq" && eq) return false;
  }
  return true;
}

function ensureFormAnswers(form) {
  const fid = String(form.id);
  if (!state.formAnswers[fid]) {
    const a = {};
    for (const f of (form.fields || [])) {
      if (f && f.key && f.default !== undefined && f.default !== null) a[f.key] = f.default;
    }
    state.formAnswers[fid] = a;
  }
  return state.formAnswers[fid];
}

function buildFieldHtml(form, field, answers) {
  const key = field.key || "";
  const ftype = field.type || "";
  const title = esc(field.title || key || "Поле");
  const desc = field.description ? `<div class="field-desc">${esc(field.description)}</div>` : "";
  const val = answers[key];
  let body = "";
  if (ftype === "boolean") {
    body = `<div class="row">
      <button type="button" class="btn ${val === true ? "active" : ""}" data-bool="1" data-key="${esc(key)}">Да</button>
      <button type="button" class="btn ${val === false ? "active" : ""}" data-bool="0" data-key="${esc(key)}">Нет</button>
    </div>`;
  } else if (ftype === "external") {
    const url = field.url || "";
    const acked = val === true;
    body = `<div class="muted" style="font-size:12px">URL (скопируй):</div>
      <code class="ext-url">${esc(url)}</code>
      <div class="row" style="margin-top:6px">
        <button type="button" class="btn ${acked ? "active" : ""}" data-ack="${esc(key)}">${acked ? "✅ Подтверждено" : "✅ Я выполнил действие"}</button>
        <a href="${esc(url)}" target="_blank" rel="noopener">🔗 открыть</a>
      </div>
      <div class="muted" style="margin-top:4px;font-size:12px">Если действие должно выполниться на Work-PC — открывай на Work-PC.</div>`;
  } else if (ftype === "string" && (field.options || []).length) {
    const opts = field.options || [];
    const custom = !!field.custom;
    const current = val === undefined || val === null ? "" : String(val);
    const list = opts.map(o => `<li><b>${esc(o.label || o.value)}</b>${o.description ? " — " + esc(o.description) : ""}</li>`).join("");
    const buttons = opts.map(o => {
      const v = String(o.value);
      const active = current === v ? "active" : "";
      return `<button type="button" class="btn opt-btn ${active}" data-opt="${esc(v)}" data-key="${esc(key)}">${current === v ? "✅ " : ""}${esc(o.label || v)}</button>`;
    }).join("");
    body = `<ul class="opt-list">${list}</ul><div class="opt-buttons">${buttons}</div>`;
    if (custom) {
      body += `<input type="text" class="custom-input" data-key="${esc(key)}" placeholder="свой вариант — введи текстом" value="${esc(current && !opts.some(o => String(o.value) === current) ? current : "")}">`;
    }
    body += `<div class="muted" style="font-size:12px;margin-top:4px">${custom ? "Выбери кнопкой или введи свой вариант текстом." : "Выбери вариант кнопкой."}</div>`;
  } else if (ftype === "multiselect") {
    const opts = field.options || [];
    const selected = Array.isArray(val) ? val : [];
    const custom = !!field.custom;
    const list = opts.map(o => `<li><b>${esc(o.label || o.value)}</b>${o.description ? " — " + esc(o.description) : ""}</li>`).join("");
    const buttons = opts.map(o => {
      const v = String(o.value);
      const active = selected.includes(v);
      return `<button type="button" class="btn opt-btn ${active ? "active" : ""}" data-toggle="${esc(v)}" data-key="${esc(key)}">${active ? "✅ " : "▫️ "}${esc(o.label || v)}</button>`;
    }).join("");
    body = `<ul class="opt-list">${list}</ul><div class="opt-buttons">${buttons}</div>`;
    if (custom) {
      body += `<div class="row" style="margin-top:6px"><input type="text" class="custom-input" data-custom-key="${esc(key)}" placeholder="свой вариант"><button type="button" class="btn small" data-add-custom="${esc(key)}">➕ Добавить</button></div>`;
    }
    if (selected.length) {
      body += `<div style="margin-top:6px">Выбрано: ${selected.map(x => `<span class="chip">${esc(x)}</span>`).join("")}</div>`;
    }
    body += `<div class="muted" style="font-size:12px;margin-top:4px">${custom ? "Отметь варианты кнопками-переключателями или добавь свой текстом." : "Отметь варианты кнопками-переключателями."}</div>`;
  } else {
    const hint = [];
    if (field.placeholder) hint.push("подсказка: " + field.placeholder);
    if (field.minLength !== undefined) hint.push("мин. символов: " + field.minLength);
    if (field.maxLength !== undefined) hint.push("макс. символов: " + field.maxLength);
    if (field.minimum !== undefined) hint.push("минимум: " + field.minimum);
    if (field.maximum !== undefined) hint.push("максимум: " + field.maximum);
    if (field.format) hint.push("формат: " + field.format);
    if (field.default !== undefined) hint.push("по умолчанию: " + field.default);
    body = `<input type="text" data-key="${esc(key)}" value="${esc(val === undefined || val === null ? "" : val)}" placeholder="${esc(field.placeholder || "")}">
      ${hint.length ? `<div class="muted" style="font-size:12px;margin-top:4px">${esc(hint.join("; "))}</div>` : ""}`;
  }
  const hidden = !!field.hidden;
  const visible = !hidden && ftype !== "external" ? fieldVisible(field, answers) : !hidden;
  return `<div class="form-field" data-field-key="${esc(key)}" data-field-type="${esc(ftype)}" ${visible ? "" : "hidden"}>
    <div class="field-title">${title}${field.required ? " *" : ""}</div>${desc}${body}
  </div>`;
}

function renderFieldValue(form, field, answers) {
  if (field.type === "external") return "";
  if (field.type === "boolean") return answers[field.key] === true ? "Да" : (answers[field.key] === false ? "Нет" : "—");
  const v = answers[field.key];
  if (Array.isArray(v)) return v.join(", ") || "—";
  if (v === undefined || v === null || v === "") return "—";
  return String(v);
}

function updateFormVisibility(form, node) {
  const answers = ensureFormAnswers(form);
  $$(".form-field", node).forEach(fieldNode => {
    const key = fieldNode.dataset.fieldKey;
    const field = (form.fields || []).find(f => f.key === key);
    if (!field) return;
    const visible = !field.hidden && fieldVisible(field, answers);
    fieldNode.hidden = !visible;
  });
}

function renderPending() {
  const area = $("#pendingArea");
  const hash = JSON.stringify({ p: state.permissions, f: state.forms.map(f => ({ id: f.id, sessionID: f.sessionID, title: f.title, fields: f.fields })) });
  if (hash === state.lastPendingHash) return;
  state.lastPendingHash = hash;
  if (!state.permissions.length && !state.forms.length) {
    area.innerHTML = "";
    return;
  }
  let html = "";
  for (const p of state.permissions) {
    const resources = (p.resources || []).map(r => `<div class="kv">• <code>${esc(r)}</code></div>`).join("");
    let srcText = "";
    if (p.source && typeof p.source === "object") {
      srcText = Object.entries(p.source).filter(([, v]) => v !== null && v !== undefined && v !== "").map(([k, v]) => `${k}=${v}`).join(" · ");
    } else if (p.source) srcText = String(p.source);
    html += `<div class="card pending-card" data-perm="${esc(p.id)}">
      <h3>🔐 Запрос разрешения</h3>
      <div class="kv">Действие: <code>${esc(p.action || "")}</code></div>
      ${resources}
      ${p.message ? `<div class="kv">Сообщение: ${esc(p.message)}</div>` : ""}
      ${srcText ? `<div class="kv">Источник: <code>${esc(srcText)}</code></div>` : ""}
      <div class="row" style="margin-top:10px">
        <button class="btn primary" data-perm-act="once" data-rid="${esc(p.id)}">✅ Разрешить один раз</button>
        <button class="btn danger" data-perm-act="reject" data-rid="${esc(p.id)}">❌ Отклонить</button>
      </div>
    </div>`;
  }
  for (const form of state.forms) {
    const fid = String(form.id);
    const answers = ensureFormAnswers(form);
    const fields = (form.fields || []).filter(f => f && f.key && !f.hidden && f.type !== "external");
    const externals = (form.fields || []).filter(f => f && f.type === "external");
    const fieldsHtml = fields.map(f => buildFieldHtml(form, f, answers)).join("");
    const extHtml = externals.map(f => buildFieldHtml(form, f, answers)).join("");
    html += `<div class="card pending-card" data-form="${esc(fid)}">
      <h3>📝 ${esc(form.title || "Форма")}</h3>
      ${form.description ? `<div class="field-desc">${esc(form.description)}</div>` : ""}
      ${extHtml}${fieldsHtml}
      <div class="row" style="margin-top:10px">
        <button class="btn primary" data-form-submit="${esc(fid)}">✅ Отправить ответ</button>
        <button class="btn danger" data-form-cancel="${esc(fid)}">❌ Отменить форму</button>
      </div>
      <div class="error form-error"></div>
    </div>`;
  }
  area.innerHTML = html;

  // permissions
  $$("[data-perm-act]", area).forEach(btn => btn.addEventListener("click", async () => {
    const sid = state.selectedId;
    const rid = btn.dataset.rid;
    const decision = btn.dataset.permAct;
    btn.disabled = true;
    try {
      await api("POST", `/api/sessions/${encodeURIComponent(sid)}/permission/${encodeURIComponent(rid)}`, { json: { decision } });
      toast(decision === "once" ? "✅ Разрешено один раз" : "❌ Отклонено");
      state.permissions = state.permissions.filter(p => String(p.id) !== rid);
      state.lastPendingHash = "";
      await loadSession(sid, true);
    } catch (e) { toast(e.message, true); btn.disabled = false; }
  }));

  // forms
  for (const form of state.forms) {
    const fid = String(form.id);
    const node = area.querySelector(`[data-form="${CSS.escape(fid)}"]`);
    if (!node) continue;
    const answers = ensureFormAnswers(form);
    const fieldByKey = {};
    for (const f of (form.fields || [])) if (f && f.key) fieldByKey[f.key] = f;
    const refresh = () => {
      updateFormVisibility(form, node);
      // обновим подписи/активность кнопок перерисовкой только полей (не трогая фокус)
      for (const f of (form.fields || [])) {
        if (f.type === "boolean") {
          $$(`[data-bool][data-key="${CSS.escape(f.key)}"]`, node).forEach(b => {
            const on = (b.dataset.bool === "1") === (answers[f.key] === true) && answers[f.key] !== undefined;
            b.classList.toggle("active", on);
          });
        } else if (f.type === "string" && (f.options || []).length) {
          const cur = answers[f.key] === undefined || answers[f.key] === null ? "" : String(answers[f.key]);
          $$(`[data-opt][data-key="${CSS.escape(f.key)}"]`, node).forEach(b => {
            const on = cur === b.dataset.opt;
            b.classList.toggle("active", on);
            if (!b.dataset.orig) b.dataset.orig = b.textContent.replace(/^✅\s*/, "");
            b.textContent = (on ? "✅ " : "") + b.dataset.orig;
          });
        } else if (f.type === "multiselect") {
          const sel = Array.isArray(answers[f.key]) ? answers[f.key] : [];
          $$(`[data-toggle][data-key="${CSS.escape(f.key)}"]`, node).forEach(b => {
            const on = sel.includes(b.dataset.toggle);
            b.classList.toggle("active", on);
            if (!b.dataset.orig) b.dataset.orig = b.textContent.replace(/^[✅▫️]\s*/, "");
            b.textContent = (on ? "✅ " : "▫️ ") + b.dataset.orig;
          });
          const chips = node.querySelector(`[data-chips="${CSS.escape(f.key)}"]`);
          if (chips) chips.innerHTML = "Выбрано: " + sel.map(x => `<span class="chip">${esc(x)}</span>`).join("");
        } else if (f.type === "external") {
          const on = answers[f.key] === true;
          $$(`[data-ack][data-key="${CSS.escape(f.key)}"]`, node).forEach(b => {
            b.classList.toggle("active", on);
            b.textContent = on ? "✅ Подтверждено" : "✅ Я выполнил действие";
          });
        }
      }
    };
    node.addEventListener("click", (ev) => {
      const t = ev.target.closest("button");
      if (!t) return;
      if (t.dataset.bool !== undefined) {
        answers[t.dataset.key] = t.dataset.bool === "1";
        refresh();
      } else if (t.dataset.opt !== undefined) {
        answers[t.dataset.key] = t.dataset.opt;
        const inp = node.querySelector(`.custom-input[data-key="${CSS.escape(t.dataset.key)}"]`);
        if (inp) inp.value = "";
        refresh();
      } else if (t.dataset.toggle !== undefined) {
        const key = t.dataset.key;
        const sel = Array.isArray(answers[key]) ? answers[key].slice() : [];
        const v = t.dataset.toggle;
        const idx = sel.indexOf(v);
        if (idx >= 0) sel.splice(idx, 1); else sel.push(v);
        answers[key] = sel;
        refresh();
      } else if (t.dataset.addCustom !== undefined) {
        const key = t.dataset.addCustom;
        const inp = node.querySelector(`.custom-input[data-custom-key="${CSS.escape(key)}"]`);
        const v = inp ? inp.value.trim() : "";
        if (!v) return;
        const sel = Array.isArray(answers[key]) ? answers[key].slice() : [];
        if (!sel.includes(v)) sel.push(v);
        answers[key] = sel;
        inp.value = "";
        refresh();
      } else if (t.dataset.ack !== undefined) {
        const key = t.dataset.ack;
        answers[key] = answers[key] === true ? false : true;
        refresh();
      }
    });
    node.addEventListener("input", (ev) => {
      const t = ev.target;
      if (t.dataset.key !== undefined && (t.classList.contains("custom-input") || t.tagName === "INPUT" && !t.dataset.customKey)) {
        if (t.dataset.customKey !== undefined) return;
        answers[t.dataset.key] = t.value;
        refresh();
      }
    });
    const submitBtn = node.querySelector("[data-form-submit]");
    if (submitBtn) submitBtn.addEventListener("click", async () => {
      const errEl = node.querySelector(".form-error");
      errEl.textContent = "";
      const payload = { ...answers };
      // убираем пустые строки, чтобы сервер применил default/required
      for (const k of Object.keys(payload)) {
        if (payload[k] === "" || payload[k] === undefined) delete payload[k];
      }
      submitBtn.disabled = true;
      try {
        await api("POST", `/api/sessions/${encodeURIComponent(state.selectedId)}/form/${encodeURIComponent(fid)}`, { json: { answer: payload } });
        toast("✅ Ответ отправлен");
        delete state.formAnswers[fid];
        state.forms = state.forms.filter(f => String(f.id) !== fid);
        state.lastPendingHash = "";
        await loadSession(state.selectedId, true);
      } catch (e) {
        errEl.textContent = "⚠️ " + e.message;
        submitBtn.disabled = false;
      }
    });
    const cancelBtn = node.querySelector("[data-form-cancel]");
    if (cancelBtn) cancelBtn.addEventListener("click", async () => {
      if (!confirm("Отменить форму?")) return;
      try {
        await api("DELETE", `/api/sessions/${encodeURIComponent(state.selectedId)}/form/${encodeURIComponent(fid)}`);
        toast("Форма отменена");
        delete state.formAnswers[fid];
        state.forms = state.forms.filter(f => String(f.id) !== fid);
        state.lastPendingHash = "";
        await loadSession(state.selectedId, true);
      } catch (e) { toast(e.message, true); }
    });
    // добавим контейнер для chips multiselect после рендера
    for (const f of (form.fields || [])) {
      if (f.type === "multiselect") {
        const fieldNode = node.querySelector(`.form-field[data-field-key="${CSS.escape(f.key)}"]`);
        if (fieldNode && !fieldNode.querySelector(`[data-chips="${CSS.escape(f.key)}"]`)) {
          const div = document.createElement("div");
          div.dataset.chips = f.key;
          div.style.marginTop = "6px";
          fieldNode.appendChild(div);
        }
      }
    }
    refresh();
  }
}

/* ---------- Composer ---------- */
function renderComposerMeta() {
  const box = $("#composerMeta");
  const d = state.draft;
  const atts = d.attachments || [];
  const frags = d.fragments || [];
  const hash = JSON.stringify([atts, frags]);
  if (hash === state.lastDraftHash) return;
  state.lastDraftHash = hash;
  if (!atts.length && !frags.length) { box.innerHTML = ""; return; }
  let html = "";
  if (atts.length) {
    html += `<div class="composer-meta-block">Вложения: ` + atts.map(a =>
      `<span class="chip">📎 ${esc(a.filename)} · ${esc(fmtSize(a.size))} <button type="button" data-rm-att="${esc(a.id)}" title="Убрать">❌</button></span>`).join("") + `</div>`;
  }
  if (frags.length) {
    html += `<div class="composer-meta-block">🎙 Голосовые фрагменты: ` + frags.map(f =>
      `<span class="chip fragment-rec">${esc((f.text || "").slice(0, 60))} <button type="button" data-rm-frag="${esc(f.id)}" title="Отменить транскрипт">❌ Отменить</button></span>`).join("") + `</div>`;
  }
  box.innerHTML = html;
  $$("[data-rm-att]", box).forEach(b => b.addEventListener("click", async () => {
    const sid = state.selectedId;
    try {
      const res = await api("DELETE", `/api/drafts/${encodeURIComponent(sid)}/attachments/${encodeURIComponent(b.dataset.rmAtt)}`);
      applyDraft(res.draft, false);
      setComposerStatus("Вложение убрано");
    } catch (e) { toast(e.message, true); }
  }));
  $$("[data-rm-frag]", box).forEach(b => b.addEventListener("click", async () => {
    const sid = state.selectedId;
    try {
      const res = await api("DELETE", `/api/drafts/${encodeURIComponent(sid)}/fragments/${encodeURIComponent(b.dataset.rmFrag)}`);
      applyDraft(res.draft, true);
      setComposerStatus("Голосовой фрагмент удалён");
    } catch (e) { toast(e.message, true); }
  }));
}

function applyDraft(draft, syncText) {
  state.draft = draft || { text: "", attachments: [], fragments: [] };
  if (syncText) {
    state.draftText = state.draft.text || "";
    $("#draftText").value = state.draftText;
    state.draftDirty = false;
    state.lastHeaderHash = "";
    renderSessionHeader();
  }
  state.lastDraftHash = "";
  renderComposerMeta();
}

async function saveDraftNow() {
  const sid = state.selectedId;
  if (!sid) return;
  const text = state.draftText;
  const seq = ++state.saveSeq;
  try {
    const res = await api("PUT", `/api/drafts/${encodeURIComponent(sid)}`, { json: { text } });
    if (state.selectedId === sid && seq === state.saveSeq) {
      state.draft = res.draft;
      state.draftDirty = false;
      state.lastDraftHash = "";
      renderComposerMeta();
      setComposerStatus("Черновик сохранён");
    }
  } catch (e) {
    setComposerStatus("⚠️ Черновик не сохранён: " + e.message);
  }
}

function scheduleSave() {
  state.draftDirty = true;
  setComposerStatus("Сохранение…");
  clearTimeout(state.saveTimer);
  state.saveTimer = setTimeout(saveDraftNow, 600);
}

async function flushDraft() {
  if (state.saveTimer) { clearTimeout(state.saveTimer); state.saveTimer = null; }
  if (state.draftDirty && state.selectedId) {
    await saveDraftNow();
  }
}

async function uploadFiles(files) {
  const sid = state.selectedId;
  if (!sid) return;
  for (const f of files) {
    if (f.size > 20 * 1024 * 1024) {
      toast(`Файл ${f.name} больше 20 МБ`, true);
      continue;
    }
    const fd = new FormData();
    fd.append("file", f, f.name || "file");
    setComposerStatus(`Загрузка ${f.name || "файла"}…`);
    try {
      const res = await api("POST", `/api/drafts/${encodeURIComponent(sid)}/attachments`, { form: fd });
      if (state.selectedId === sid) {
        applyDraft(res.draft, false);
        setComposerStatus("Файл прикреплён");
      }
    } catch (e) { toast(e.message, true); setComposerStatus(""); }
  }
}

async function uploadVoice(blob, filename) {
  const sid = state.selectedId;
  if (!sid) return;
  const fd = new FormData();
  fd.append("audio", blob, filename || "voice.webm");
  setComposerStatus("🎙 Распознаю голосовое…");
  try {
    const res = await api("POST", `/api/drafts/${encodeURIComponent(sid)}/voice`, { form: fd });
    if (state.selectedId === sid) {
      applyDraft(res.draft, true);
      setComposerStatus("🎙 Распознано: " + (res.text || "").slice(0, 200));
    }
  } catch (e) {
    setComposerStatus("");
    toast(e.message, true);
  }
}

async function toggleRecording() {
  const btn = $("#recordBtn");
  if (state.recorder) {
    try { state.recorder.stop(); } catch (_) {}
    return;
  }
  if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia || !window.MediaRecorder) {
    toast("Запись недоступна в этом браузере — загрузите аудиофайл кнопкой «🎧 Аудио»", true);
    return;
  }
  try {
    const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
    const rec = new MediaRecorder(stream);
    state.recordingChunks = [];
    rec.ondataavailable = (e) => { if (e.data && e.data.size) state.recordingChunks.push(e.data); };
    rec.onstop = () => {
      stream.getTracks().forEach(t => t.stop());
      state.recorder = null;
      btn.textContent = "● Записать голос";
      btn.classList.remove("active");
      const blob = new Blob(state.recordingChunks, { type: rec.mimeType || "audio/webm" });
      state.recordingChunks = [];
      if (blob.size > 0) uploadVoice(blob, "voice.webm");
    };
    rec.start();
    state.recorder = rec;
    btn.textContent = "⏹ Остановить запись";
    btn.classList.add("active");
    setComposerStatus("🎙 Идёт запись…");
  } catch (e) {
    toast("Нет доступа к микрофону: " + e.message, true);
  }
}

async function sendDraft(delivery) {
  const sid = state.selectedId;
  if (!sid) return;
  await flushDraft();
  if (!(state.draftText || "").trim() && !(state.draft.attachments || []).length) {
    toast("Черновик пуст", true);
    return;
  }
  const btn = $("#sendBtn");
  btn.disabled = true;
  const payload = delivery ? { delivery } : {};
  try {
    await api("POST", `/api/sessions/${encodeURIComponent(sid)}/send`, { json: payload });
    state.draft = { text: "", attachments: [], fragments: [] };
    state.draftText = "";
    state.draftDirty = false;
    state.lastDraftHash = "";
    state.lastHeaderHash = "";
    $("#draftText").value = "";
    $("#busyPanel").hidden = true;
    renderComposerMeta();
    setComposerStatus("");
    toast("🚀 Промпт отправлен");
    await refreshAll(true);
  } catch (e) {
    if (e.data && e.data.busy) {
      const pref = state.settings && state.settings.busy_behavior;
      if (!delivery && (pref === "queue" || pref === "steer")) {
        btn.disabled = false;
        return sendDraft(pref);
      }
      $("#busyPanel").hidden = false;
    } else {
      toast(e.message, true);
    }
  } finally {
    btn.disabled = false;
  }
}

/* ---------- Session view / loading ---------- */
async function openSession(sid) {
  if (state.selectedId === sid) {
    state.view = "session";
    renderViews();
    renderRecent();
    return;
  }
  await flushDraft();
  state.selectedId = sid;
  state.view = "session";
  state.detail = null;
  state.session = null;
  state.permissions = [];
  state.forms = [];
  state.messages = [];
  state.draft = { text: "", attachments: [], fragments: [] };
  state.draftText = "";
  state.draftDirty = false;
  state.formAnswers = {};
  state.lastHeaderHash = "";
  state.lastMessagesHash = "";
  state.lastPendingHash = "";
  state.lastDraftHash = "";
  state.pulseSig = null;
  $("#draftText").value = "";
  $("#busyPanel").hidden = true;
  setComposerStatus("");
  renderViews();
  renderRecent();
  renderProjectsSidebar();
  try {
    await loadSession(sid, false);
  } catch (e) {
    if (!e.offline) toast(e.message, true);
    else setOnline(false);
  }
}

async function loadSession(sid, silent) {
  const seq = ++state.loadSeq;
  let data;
  try {
    data = await api("GET", `/api/sessions/${encodeURIComponent(sid)}`);
  } catch (e) {
    if (e.offline) setOnline(false);
    if (!silent) {
      $("#messagesArea").innerHTML = `<div class="card muted">${e.offline ? "⚠️ Work-PC/OpenCode недоступны" : esc(e.message)}</div>`;
    }
    throw e;
  }
  if (seq !== state.loadSeq || state.selectedId !== sid) return;
  const isNewSession = !state.session || state.session.id !== sid || !state.detail;
  state.detail = data;
  state.pulseSig = data.pulse_sig || null;
  state.session = data.session;
  state.permissions = data.permissions || [];
  state.forms = data.forms || [];
  state.messages = data.messages || [];
  state.settings = data.settings || state.settings;
  setOnline(true);
  const serverDraft = data.draft || { text: "", attachments: [], fragments: [] };
  if (isNewSession || !silent) {
    state.draft = serverDraft;
    if (!state.draftDirty) {
      state.draftText = serverDraft.text || "";
      $("#draftText").value = state.draftText;
    }
    state.lastDraftHash = "";
    renderMessages(true);
  } else {
    const draftChanged = JSON.stringify([serverDraft.attachments, serverDraft.fragments]) !== JSON.stringify([state.draft.attachments, state.draft.fragments]);
    state.draft = serverDraft;
    if (!state.draftDirty && (serverDraft.text || "") !== state.draftText) {
      // текст изменился на сервере (например, голос из другой вкладки)
      state.draftText = serverDraft.text || "";
      $("#draftText").value = state.draftText;
    }
    if (draftChanged) state.lastDraftHash = "";
    renderMessages(false);
  }
  renderSessionHeader();
  renderPending();
  renderComposerMeta();
}

async function loadRecent() {
  try {
    const res = await api("GET", "/api/recent?limit=10");
    const sessions = res.sessions || [];
    const changed = JSON.stringify(sessions) !== JSON.stringify(state.recent);
    state.recent = sessions;
    if (changed || !state._recentRendered) {
      state._recentRendered = true;
      renderRecent();
    }
  } catch (e) {
    if (e.offline) setOnline(false);
  }
}

async function loadFolder(path) {
  try {
    const res = await api("GET", `/api/folders?path=${encodeURIComponent(path || "Projects")}`);
    const prevHash = state._folderHash || "";
    const folder = {
      path: res.path,
      directory: res.directory,
      parent: res.parent,
      crumbs: res.crumbs || [],
      dirs: res.dirs || [],
      sessions: res.sessions || [],
    };
    const newHash = JSON.stringify(folder) + "|" + state.selectedId;
    state.folder = folder;
    if (newHash !== prevHash) {
      state._folderHash = newHash;
      renderProjectsSidebar();
      renderFolderView();
    }
  } catch (e) {
    if (e.offline) setOnline(false);
    else toast(e.message, true);
  }
}

async function openFolder(path) {
  await flushDraft();
  state.view = "folder";
  state.sideTab = "projects";
  renderViews();
  renderSidebarTabs();
  await loadFolder(path);
}

/* ---------- Views ---------- */
function renderViews() {
  $("#welcomeView").hidden = state.view !== "welcome";
  $("#folderView").hidden = state.view !== "folder";
  $("#sessionView").hidden = state.view !== "session";
  $("#settingsView").hidden = state.view !== "settings";
  if (state.view === "folder") renderFolderView();
  if (state.view === "session" && !state.session) {
    $("#sessionHeader").innerHTML = `<div class="muted">Загрузка сессии…</div>`;
  }
}

function renderSettings() {
  const st = state.settings;
  if (!st) return;
  $$("[data-setting]").forEach(inp => {
    inp.checked = !!st[inp.dataset.setting];
  });
  const sel = $("#busyBehavior");
  if (sel) sel.value = st.busy_behavior || "ask";
}

async function loadSettings() {
  try {
    const res = await api("GET", "/api/settings");
    state.settings = res.settings;
    renderSettings();
  } catch (e) { /* offline */ }
}

/* ---------- Models modal ---------- */
async function ensureModels(force) {
  if (state.modelsLoaded && !force) return;
  const res = await api("GET", "/api/models" + (force ? "?force=1" : ""));
  state.models = res.models || [];
  state.modelsDefault = res.default || null;
  state.modelsLoaded = true;
  const sel = $("#modelProvider");
  const provs = Array.from(new Set(state.models.map(m => m.providerID).filter(Boolean))).sort();
  sel.innerHTML = `<option value="">Все провайдеры</option>` + provs.map(p => `<option value="${esc(p)}">${esc(p)}</option>`).join("");
}

function currentModelRef() {
  if (state.modelsTarget === "new") return state.newSession.model || state.modelsDefault;
  return state.session ? state.session.model : null;
}

function renderModelList() {
  const q = ($("#modelSearch").value || "").trim().toLowerCase();
  const prov = $("#modelProvider").value;
  const cur = currentModelRef();
  const curId = cur && cur.id;
  const curProv = cur && cur.providerID;
  let list = state.models.filter(m => {
    if (prov && m.providerID !== prov) return false;
    if (!q) return true;
    return ((m.name || "") + " " + (m.id || "") + " " + (m.providerID || "")).toLowerCase().includes(q);
  });
  const box = $("#modelList");
  if (!list.length) { box.innerHTML = `<div class="muted">Модели не найдены.</div>`; return; }
  const shown = list.slice(0, 400);
  box.innerHTML = shown.map(m => {
    const isCur = curId && m.id === curId && m.providerID === curProv;
    return `<button type="button" class="model-item ${isCur ? "current" : ""}" data-model-id="${esc(m.id)}" data-provider="${esc(m.providerID || "")}">
      <span>${isCur ? "✅ " : ""}<b>${esc(m.name || m.id)}</b><br><span class="muted" style="font-size:12px">${esc(m.providerID)}/${esc(m.id)}</span></span>
    </button>`;
  }).join("") + (list.length > shown.length ? `<div class="muted">Показаны первые ${shown.length} из ${list.length} — уточни поиск.</div>` : "");
  $$(".model-item", box).forEach(btn => btn.addEventListener("click", () => pickModel(btn.dataset.modelId, btn.dataset.provider)));
}

async function openModelModal(target) {
  state.modelsTarget = target;
  $("#modelModalTitle").textContent = target === "new" ? "Модель новой сессии" : "Модель для сессии";
  $("#modelSearch").value = "";
  $("#modalModel").hidden = false;
  $("#modelList").innerHTML = `<div class="muted">Загрузка моделей…</div>`;
  try {
    await ensureModels(false);
    $("#modelProvider").value = "";
    renderModelList();
  } catch (e) {
    $("#modelList").innerHTML = `<div class="error">${esc(e.message)}</div>`;
  }
}

async function pickModel(id, provider) {
  const ref = { id, providerID: provider, variant: "default" };
  if (state.modelsTarget === "new") {
    state.newSession.model = ref;
    $("#newModelLabel").textContent = modelLabel(ref);
    $("#modalModel").hidden = true;
    return;
  }
  const sid = state.selectedId;
  if (!sid) return;
  try {
    await api("POST", `/api/sessions/${encodeURIComponent(sid)}/model`, { json: { model: ref } });
    $("#modalModel").hidden = true;
    toast("🧠 Модель изменена на " + modelLabel(ref));
    await loadSession(sid, true);
  } catch (e) { toast(e.message, true); }
}

/* ---------- New session modal ---------- */
async function openNewModal() {
  const f = state.folder;
  state.newSession = { directory: f.directory, relPath: f.path, title: "", model: null };
  $("#newDir").textContent = f.directory;
  $("#newTitle").value = "";
  $("#newError").textContent = "";
  $("#newModelLabel").textContent = "по умолчанию (последняя выбранная)";
  $("#modalNew").hidden = false;
  try { await ensureModels(false); } catch (_) {}
}

async function createNewSession() {
  const st = state.newSession;
  const errEl = $("#newError");
  errEl.textContent = "";
  const btn = $("#newCreateBtn");
  btn.disabled = true;
  try {
    const payload = { directory: st.directory };
    if (st.title.trim()) payload.title = st.title.trim();
    if (st.model) payload.model = st.model;
    const res = await api("POST", "/api/sessions", { json: payload });
    $("#modalNew").hidden = true;
    toast("✅ Сессия создана");
    await loadRecent();
    if (res.session && res.session.id) await openSession(res.session.id);
  } catch (e) {
    errEl.textContent = "⚠️ " + e.message;
  } finally {
    btn.disabled = false;
  }
}

/* ---------- Refresh ---------- */
async function refreshAll(manual = false) {
  if (state.refreshing) return;
  if (document.visibilityState === "hidden" && !manual) return;
  state.refreshing = true;
  try {
    const st = await api("GET", "/api/status" + (manual ? "?force=1" : ""));
    setOnline(!!st.status.online);
    if (state.online) {
      await loadRecent();
      if (state.sideTab === "projects" || state.view === "folder") {
        await loadFolder(state.folder.path);
      }
      if (state.view === "settings") await loadSettings();
      if (state.selectedId && state.view === "session" && state.session) {
        if (manual) {
          await loadSession(state.selectedId, true);
        } else {
          try {
            const p = await api("GET", `/api/sessions/${encodeURIComponent(state.selectedId)}/pulse`);
            if (p.pulse_sig !== state.pulseSig) {
              await loadSession(state.selectedId, true);
            }
          } catch (e) {
            if (e.offline) setOnline(false);
          }
        }
      }
    }
  } catch (e) {
    if (e.offline) setOnline(false);
  } finally {
    state.refreshing = false;
  }
}

function scheduleSseRefresh() {
  clearTimeout(state.sseTimer);
  state.sseTimer = setTimeout(() => refreshAll(false), 900);
}

function connectSse() {
  try {
    const es = new EventSource("/api/events");
    es.onmessage = () => scheduleSseRefresh();
    es.onerror = () => { /* EventSource сам переподключится; есть fallback-опрос */ };
  } catch (_) { /* fallback-опрос */ }
}

/* ---------- Wiring ---------- */
function bindStatic() {
  $("#navHome").addEventListener("click", () => {
    state.view = "welcome";
    state.sideTab = "recent";
    renderSidebarTabs();
    renderViews();
    loadRecent();
  });
  $("#navSettings").addEventListener("click", async () => {
    state.view = "settings";
    renderViews();
    await loadSettings();
  });
  $("#refreshBtn").addEventListener("click", () => refreshAll(true));

  $$(".tabbtn").forEach(btn => btn.addEventListener("click", () => {
    state.sideTab = btn.dataset.tab;
    renderSidebarTabs();
    if (state.sideTab === "projects") loadFolder(state.folder.path);
    else loadRecent();
  }));

  $("#newSessionBtn").addEventListener("click", () => openNewModal());

  const ta = $("#draftText");
  ta.addEventListener("input", () => {
    state.draftText = ta.value;
    scheduleSave();
  });

  $("#sendBtn").addEventListener("click", () => sendDraft(null));
  $("#sendQueueBtn").addEventListener("click", () => sendDraft("queue"));
  $("#sendSteerBtn").addEventListener("click", () => sendDraft("steer"));
  $("#busyCancelBtn").addEventListener("click", () => { $("#busyPanel").hidden = true; });
  $("#clearBtn").addEventListener("click", async () => {
    const sid = state.selectedId;
    if (!sid) return;
    if (!confirm("Очистить черновик (текст, вложения, голосовые фрагменты)?")) return;
    clearTimeout(state.saveTimer);
    try {
      const res = await api("DELETE", `/api/drafts/${encodeURIComponent(sid)}`);
      state.lastHeaderHash = "";
      applyDraft(res.draft, true);
      setComposerStatus("Черновик очищен");
    } catch (e) { toast(e.message, true); }
  });

  $("#fileInput").addEventListener("change", async (ev) => {
    const files = Array.from(ev.target.files || []);
    ev.target.value = "";
    if (files.length) await uploadFiles(files);
  });
  $("#audioInput").addEventListener("change", async (ev) => {
    const files = Array.from(ev.target.files || []);
    ev.target.value = "";
    for (const f of files) {
      if (f.size > 20 * 1024 * 1024) { toast("Аудио больше 20 МБ", true); continue; }
      await uploadVoice(f, f.name || "audio.webm");
    }
  });
  $("#recordBtn").addEventListener("click", toggleRecording);

  const composer = $("#composer");
  composer.addEventListener("dragover", (ev) => { ev.preventDefault(); composer.style.borderColor = "var(--accent)"; });
  composer.addEventListener("dragleave", () => { composer.style.borderColor = ""; });
  composer.addEventListener("drop", async (ev) => {
    ev.preventDefault();
    composer.style.borderColor = "";
    const files = Array.from((ev.dataTransfer && ev.dataTransfer.files) || []);
    if (files.length) await uploadFiles(files);
  });

  // settings
  $$("[data-setting]").forEach(inp => inp.addEventListener("change", async () => {
    try {
      const res = await api("PATCH", "/api/settings", { json: { [inp.dataset.setting]: inp.checked } });
      state.settings = res.settings;
      renderSettings();
      toast("Сохранено");
      refreshAll(true);
    } catch (e) { toast(e.message, true); renderSettings(); }
  }));
  $("#busyBehavior").addEventListener("change", async (ev) => {
    try {
      const res = await api("PATCH", "/api/settings", { json: { busy_behavior: ev.target.value } });
      state.settings = res.settings;
      toast("Сохранено");
    } catch (e) { toast(e.message, true); renderSettings(); }
  });

  // modals
  $("#modelCloseBtn").addEventListener("click", () => { $("#modalModel").hidden = true; });
  $("#modelSearch").addEventListener("input", renderModelList);
  $("#modelProvider").addEventListener("change", renderModelList);
  $("#modalModel").addEventListener("click", (ev) => { if (ev.target.id === "modalModel") $("#modalModel").hidden = true; });

  $("#newCloseBtn").addEventListener("click", () => { $("#modalNew").hidden = true; });
  $("#newCancelBtn").addEventListener("click", () => { $("#modalNew").hidden = true; });
  $("#newCreateBtn").addEventListener("click", createNewSession);
  $("#newModelBtn").addEventListener("click", () => openModelModal("new"));
  $("#newTitle").addEventListener("input", (ev) => { state.newSession.title = ev.target.value; });
  $("#modalNew").addEventListener("click", (ev) => { if (ev.target.id === "modalNew") $("#modalNew").hidden = true; });

  window.addEventListener("beforeunload", () => {
    if (state.draftDirty && state.selectedId) {
      const data = JSON.stringify({ text: state.draftText });
      try { navigator.sendBeacon(`/api/drafts/${encodeURIComponent(state.selectedId)}`, new Blob([data], { type: "application/json" })); } catch (_) {}
    }
  });
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "hidden" && state.draftDirty) flushDraft();
  });
}

/* ---------- Init ---------- */
async function init() {
  bindStatic();
  renderSidebarTabs();
  renderViews();
  await loadSettings();
  renderSettings();
  await refreshAll(true);
  connectSse();
  setInterval(() => refreshAll(false), 3200);
}

init();
