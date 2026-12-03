"use strict";
// AISI Lab Factory — новый рабочий экран. Один и тот же для Mac, телефона и браузера.
// Чат показывает только работу: сообщения владельца, ответы, картинки, файлы, блокеры.
// Ход работы (кто и какой моделью работает) — во вкладке «Процесс».

const S = { csrf: null, convs: [], conv: null, msgs: [], tasks: [], tab: "process",
            sending: false, lastSig: "", online: false };
const $ = (id) => document.getElementById(id);

function el(tag, cls, text) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text != null) e.textContent = text;
  return e;
}

async function api(path, body) {
  const opt = { cache: "no-store", headers: { "Content-Type": "application/json" } };
  if (S.csrf) opt.headers["X-CSRF-Token"] = S.csrf;
  if (body !== undefined) { opt.method = "POST"; opt.body = JSON.stringify(body); }
  let r;
  try { r = await fetch(path, opt); } catch (e) { setOnline(false); throw e; }
  setOnline(true);
  if (r.status === 401 && !path.startsWith("/api/auth/")) { showLogin(); throw new Error("401"); }
  if (!r.ok) {
    let msg = String(r.status);
    try { msg = (await r.json()).error || msg; } catch (_) {}
    throw new Error(msg);
  }
  return r.json();
}

function setOnline(on) {
  if (S.online === on) return;
  S.online = on;
  const p = $("server-pill");
  p.className = "pill " + (on ? "on" : "off");
  $("server-text").textContent = on ? "Сервер на связи" : "Нет связи с сервером";
}

// ---------- вход ----------
async function authStatus() {
  const r = await fetch("/api/auth/status", { cache: "no-store" });
  const s = await r.json();
  S.csrf = s.csrf || null;
  return s;
}
async function showLogin() {
  $("app").hidden = true; $("login").hidden = false;
  try { await authStatus(); } catch (_) {}
  $("login-password").focus();
}
$("login-form").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const err = $("login-err"); err.hidden = true;
  try {
    const body = { password: $("login-password").value, csrf: S.csrf };
    const login = $("login-user").value.trim();
    if (login) body.login = login;  // пусто — вход владельца по одному паролю, как раньше
    const a = await api("/api/auth/login", body);
    if (!a.ok) throw new Error(a.error || "отказ");
    S.csrf = a.csrf || S.csrf;
    $("login-password").value = "";
    try { showMe(await authStatus()); } catch (_) {}
    start();
  } catch (e) {
    err.textContent = e.message === "401" || e.message === "403" || /invalid/.test(e.message) ? "Неверный логин или пароль" : "Ошибка входа: " + e.message;
    err.hidden = false;
  }
});
// ---------- кто вошёл; учётки (только владелец) ----------
function showMe(s) {
  const name = (s && (s.display_name || s.login)) || "Владелец";
  $("me-name").textContent = name;
  $("me-initials").textContent = name.split(/\s+/).map((w) => w[0] || "").join("").slice(0, 2).toUpperCase();
  // Сотрудник не видит управление учётками и ключами.
  $("users-open").hidden = !(s && s.role === "owner");
  $("orkey-open").hidden = !(s && s.role === "owner");
  if (s && s.role === "owner") firstKey();
}

// ---------- ключ OpenRouter (только владелец) ----------
function renderKey(k) {
  const st = $("orkey-status"); st.textContent = "";
  if (k.saved) {
    st.append("Сохранён ключ ", el("b", null, "…" + k.last4));
    if (k.credits) st.append(", остаток ", el("b", null, "$" + Number(k.credits.remaining_usd).toFixed(2)), " (пополнено $" + Number(k.credits.total_usd).toFixed(2) + ", потрачено $" + Number(k.credits.used_usd).toFixed(2) + ")");
    else if (k.credits_error) st.append(" · баланс не получен: " + k.credits_error);
  } else {
    st.append("Ключ OpenRouter не сохранён: без него фабрика не может звать модели. Введи свой ключ (https://openrouter.ai/keys).");
  }
  $("orkey-keep").hidden = !k.saved;
  $("orkey-form").hidden = !k.can_change;
  $("orkey-nochange").hidden = !!k.can_change;
  $("orkey-title").textContent = k.saved ? "Сменить ключ" : "Ввести ключ";
}
async function openKey(check) {
  $("orkey").hidden = false; $("orkey-err").hidden = true;
  try { renderKey(await api("/api/settings/openrouter-key" + (check ? "" : "?check=0"))); }
  catch (e) { $("orkey-status").textContent = "Нет данных: " + e.message; }
}
async function firstKey() {
  // Первый вход в новую фабрику: ключа ещё нет — сразу просим его.
  if (S.keyAsked) return;
  S.keyAsked = true;
  try {
    const k = await api("/api/settings/openrouter-key?check=0");
    if (!k.saved && k.can_change) { $("orkey").hidden = false; renderKey(k); $("orkey-input").focus(); }
  } catch (_) {}
}
$("orkey-open").addEventListener("click", () => openKey(true));
$("orkey-close").addEventListener("click", () => { $("orkey-input").value = ""; $("orkey").hidden = true; });
$("orkey-keep").addEventListener("click", async () => {
  try { await api("/api/settings/openrouter-key", { action: "keep" }); $("orkey-input").value = ""; $("orkey").hidden = true; }
  catch (e) { $("orkey-err").textContent = e.message; $("orkey-err").hidden = false; }
});
$("orkey-form").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const err = $("orkey-err"); err.hidden = true;
  const key = $("orkey-input").value.trim();
  if (!key) { err.textContent = "Вставь ключ"; err.hidden = false; return; }
  $("orkey-save").disabled = true; $("orkey-status").textContent = "Проверяю ключ в OpenRouter…";
  try {
    const k = await api("/api/settings/openrouter-key", { action: "set", key });
    $("orkey-input").value = "";
    renderKey(k);
    $("orkey-status").prepend("Ключ проверен и сохранён. ");
  } catch (e) {
    // Неверный ключ не сохранён: показываем причину и прежнее состояние.
    try { renderKey(await api("/api/settings/openrouter-key?check=0")); } catch (_) {}
    err.textContent = e.message; err.hidden = false;
  }
  finally { $("orkey-save").disabled = false; }
});
function money(v) { return v == null ? "—" : "$" + Number(v).toFixed(4); }
async function loadUsers() {
  const [u, sp] = await Promise.all([api("/api/users"), api("/api/spend/by-user")]);
  const spend = {};
  (sp.users || []).forEach((r) => { spend[r.actor] = r; });
  const box = $("users-list"); box.textContent = "";
  u.users.forEach((x) => {
    const row = el("div", "urow");
    const who = el("div", "grow");
    who.append(el("b", null, x.display_name), document.createTextNode(" "), el("small", null, x.login + " · " + (x.role === "owner" ? "владелец" : "сотрудник") + (x.disabled ? " · отключён" : "")));
    const s = spend[x.login];
    row.append(who, el("small", null, "расход " + (s ? money(s.accounted_upper_usd) + " (подтв. " + money(s.confirmed_usd) + ", вызовов " + s.calls + ")" : "$0")));
    if (x.role !== "owner") {
      // Лимит сотрудника на месяц: при превышении фабрика отказывает, а не тратит.
      row.append(el("small", null, "в этом месяце " + money(s ? s.month_upper_usd : 0) + " из $" + Number(x.spend_limit_usd || 0).toFixed(2)));
      const lim = el("input", "limin"); lim.type = "number"; lim.min = "0"; lim.step = "1"; lim.value = x.spend_limit_usd;
      lim.title = "Лимит, $ в месяц"; lim.setAttribute("aria-label", "Лимит " + x.login + ", $ в месяц");
      const setLim = el("button", "iconbtn", "Лимит");
      setLim.onclick = async () => {
        try { await api("/api/users", { action: "limit", login: x.login, spend_limit_usd: Number(lim.value) }); await loadUsers(); } catch (e) { $("users-err").textContent = e.message; $("users-err").hidden = false; }
      };
      row.append(lim, setLim);
      const pw = el("button", "iconbtn", "Пароль");
      // Без prompt(): окно Mac может не показывать системные диалоги страницы.
      pw.onclick = () => {
        S.userPw = x.login;
        $("users-login").value = x.login; $("users-login").readOnly = true;
        $("users-form-title").textContent = "Новый пароль для " + x.login;
        $("users-submit").textContent = "Сменить пароль";
        $("users-pass").focus();
      };
      const off = el("button", "iconbtn", x.disabled ? "Включить" : "Отключить");
      off.onclick = async () => {
        try { await api("/api/users", { action: x.disabled ? "enable" : "disable", login: x.login }); await loadUsers(); } catch (e) { $("users-err").textContent = e.message; $("users-err").hidden = false; }
      };
      row.append(pw, off);
    }
    box.append(row);
  });
}
$("users-open").addEventListener("click", async () => {
  $("users").hidden = false;
  try { await loadUsers(); } catch (e) { $("users-list").textContent = "Нет данных: " + e.message; }
});
function resetUserForm() {
  S.userPw = null;
  $("users-login").value = ""; $("users-login").readOnly = false; $("users-name").value = ""; $("users-pass").value = "";
  $("users-form-title").textContent = "Новый сотрудник (работает на ключе OpenRouter владельца)";
  $("users-submit").textContent = "Создать";
}
$("users-close").addEventListener("click", () => { resetUserForm(); $("users").hidden = true; });
$("users-form").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const err = $("users-err"); err.hidden = true;
  try {
    if (S.userPw) await api("/api/users", { action: "password", login: S.userPw, password: $("users-pass").value });
    else await api("/api/users", { action: "create", login: $("users-login").value.trim(), display_name: $("users-name").value.trim() || undefined, password: $("users-pass").value });
    resetUserForm();
    await loadUsers();
  } catch (e) { err.textContent = e.message; err.hidden = false; }
});

$("logout").addEventListener("click", async () => {
  try { await api("/api/auth/logout", {}); } catch (_) {}
  showLogin();
});

// ---------- диалоги ----------
function convLabel(c) {
  const t = c.title || c.conversation_id;
  return t.replace(/^ИИ-директор\s*[—-]\s*/, "") || t;
}
async function loadConvs() {
  const all = await api("/api/chat/conversations");
  S.convs = all.filter((c) => c.kind !== "agent");
  const box = $("convs"); box.textContent = "";
  for (const c of S.convs) {
    const b = el("button", "conv" + (S.conv === c.conversation_id ? " act" : ""));
    b.append(el("b", null, convLabel(c)));
    const running = S.tasks.some((t) => t.conversation_id === c.conversation_id && t.status === "RUNNING");
    // The owner sees members' dialogs too: mark whose they are.
    b.append(el("small", null, (c.owner_login ? c.owner_login + " · " : "") + (running ? "● идёт работа" : when(c.updated_at))));
    b.onclick = () => { openConv(c.conversation_id); $("nav").classList.remove("open"); };
    box.append(b);
  }
  if (!S.conv && S.convs.length) {
    const saved = localStorage.getItem("aisiConv");
    openConv(S.convs.some((c) => c.conversation_id === saved) ? saved : S.convs[0].conversation_id);
  }
}
function when(iso) {
  if (!iso) return "";
  const d = new Date(iso), now = new Date();
  const hm = d.toLocaleTimeString("ru-RU", { hour: "2-digit", minute: "2-digit" });
  return d.toDateString() === now.toDateString() ? "сегодня " + hm : d.toLocaleDateString("ru-RU") + " " + hm;
}
function openConv(id) {
  S.conv = id; S.graph = null; S.gview.open.clear(); S.gview.sel = null; S.lastSig = null; S.msgs = []; renderFeed(); localStorage.setItem("aisiConv", id);
  const c = S.convs.find((x) => x.conversation_id === id) || {};
  $("chat-title").textContent = convLabel(c);
  $("chat-sub").textContent = "ИИ-директор · проект";
  for (const b of document.querySelectorAll(".conv")) b.classList.remove("act");
  loadConvs().catch(() => {});
  loadSelection();
  refresh();
}

// ---------- сообщения ----------
async function loadMsgs() {
  if (!S.conv) return;
  const msgs = await api("/api/chat/messages?view=work&conversation_id=" + encodeURIComponent(S.conv));
  const sig = msgs.map((m) => m.message_id + ":" + (m.attachments || []).length).join("|");
  if (sig === S.lastSig) return;
  S.lastSig = sig; S.msgs = msgs; renderFeed();
}

function renderFeed() {
  const feed = $("feed");
  const atBottom = feed.scrollHeight - feed.scrollTop - feed.clientHeight < 120;
  feed.textContent = "";
  if (!S.msgs.length) {
    feed.append(el("div", "empty", "Напиши директору задачу — он сам соберёт команду, подберёт модели и пришлёт сюда результат: текст, картинки, файлы."));
  }
  for (const m of S.msgs) feed.append(renderMsg(m));
  if (runningHere()) {
    const w = el("div", "working");
    w.append(el("span", "dot live"), el("span", null, "Директор работает — подробности во вкладке «Процесс»"));
    feed.append(w);
  }
  if (atBottom || !feed.dataset.seen) { feed.scrollTop = feed.scrollHeight; feed.dataset.seen = "1"; }
}

function renderMsg(m) {
  const owner = m.role === "owner" || m.role === "user";
  const block = m.role === "status";
  const box = el("div", "msg" + (owner ? " owner" : "") + (block ? " block" : ""));
  const who = el("div", "who");
  if (owner) who.textContent = "Ты · " + when(m.created_at);
  else { const b = el("b", null, block ? "Фабрика" : "Директор"); who.append(b, document.createTextNode(" · " + when(m.created_at))); }
  const bubble = el("div", "bubble");
  if (owner || block) bubble.textContent = m.text;
  else bubble.append(md(m.text || ""));
  const atts = (m.attachments || []).filter((a) => !/\.md$/i.test(a.name || "") || (m.text || "").length < 40);
  if (atts.length) {
    const wrap = el("div", "att");
    for (const a of atts) wrap.append(renderAtt(a));
    bubble.append(wrap);
  }
  box.append(who, bubble);
  return box;
}

function attUrl(a) { return "/api/chat/attachments/" + a.attachment_id + "/content"; }
function renderAtt(a) {
  const mime = a.mime_type || "";
  if (mime.startsWith("image/")) {
    const img = el("img"); img.alt = a.name || "картинка"; img.loading = "lazy"; img.src = attUrl(a);
    img.onclick = () => { const lb = $("lightbox"); lb.querySelector("img").src = img.src; lb.hidden = false; };
    return img;
  }
  if (mime.startsWith("video/")) { const v = el("video"); v.controls = true; v.src = attUrl(a); return v; }
  const f = el("a", "file"); f.href = attUrl(a); f.download = a.name || "file";
  const ext = ((a.name || "").split(".").pop() || "file").toUpperCase().slice(0, 4);
  f.append(el("i", null, ext), el("span", null, (a.name || "файл") + (a.size_bytes ? " · " + kb(a.size_bytes) : "")));
  return f;
}
function kb(n) { return n > 1048576 ? (n / 1048576).toFixed(1) + " МБ" : Math.max(1, Math.round(n / 1024)) + " КБ"; }
$("lightbox").onclick = () => { $("lightbox").hidden = true; };

// Безопасный мини-markdown: только textContent, текст модели никогда не вставляется как HTML.
function md(src) {
  const root = document.createDocumentFragment();
  const lines = src.replace(/\r/g, "").split("\n");
  let i = 0, list = null;
  const flush = () => { list = null; };
  while (i < lines.length) {
    const line = lines[i];
    if (/^```/.test(line)) {
      flush();
      const pre = el("pre"), code = el("code"); const buf = [];
      i++; while (i < lines.length && !/^```/.test(lines[i])) buf.push(lines[i++]);
      i++; code.textContent = buf.join("\n"); pre.append(code); root.append(pre); continue;
    }
    const h = line.match(/^(#{1,4})\s+(.*)/);
    if (h) { flush(); const e = el("h" + Math.min(3, h[1].length)); inline(e, h[2]); root.append(e); i++; continue; }
    const li = line.match(/^\s*(?:[-*•]|\d+[.)])\s+(.*)/);
    if (li) {
      if (!list) { list = el(/^\s*\d/.test(line) ? "ol" : "ul"); root.append(list); }
      const e = el("li"); inline(e, li[1]); list.append(e); i++; continue;
    }
    if (!line.trim()) { flush(); i++; continue; }
    flush(); const p = el("p"); inline(p, line); root.append(p); i++;
  }
  return root;
}
function inline(node, text) {
  const re = /(\*\*[^*]+\*\*|`[^`]+`|\[[^\]]+\]\((https?:\/\/[^)\s]+)\))/g;
  let last = 0, m;
  while ((m = re.exec(text))) {
    if (m.index > last) node.append(document.createTextNode(text.slice(last, m.index)));
    const t = m[0];
    if (t.startsWith("**")) node.append(el("strong", null, t.slice(2, -2)));
    else if (t.startsWith("`")) node.append(el("code", null, t.slice(1, -1)));
    else { const a = el("a", null, t.slice(1, t.indexOf("]"))); a.href = m[2]; a.target = "_blank"; a.rel = "noopener noreferrer"; node.append(a); }
    last = m.index + t.length;
  }
  if (last < text.length) node.append(document.createTextNode(text.slice(last)));
}

// ---------- вложения владельца ----------
S.pending = [];  // {key, name, file, upload_id, state: "up"|"ok"|"bad", preview}
function addFiles(list) {
  for (const file of list) {
    if (S.pending.length >= 16) break;
    const item = { key: Math.random().toString(36).slice(2), name: file.name || "file", file, state: "up" };
    if (file.type && file.type.startsWith("image/")) item.preview = URL.createObjectURL(file);
    S.pending.push(item); renderPending(); upload(item);
  }
}
async function upload(item) {
  if (item.file.size > 64 * 1024 * 1024) { item.state = "bad"; item.err = "больше 64 МБ"; renderPending(); return; }
  try {
    const headers = { "Content-Type": "application/octet-stream" };
    if (S.csrf) headers["X-CSRF-Token"] = S.csrf;
    const r = await fetch("/api/chat/uploads?name=" + encodeURIComponent(item.name), { method: "POST", headers, body: item.file });
    if (r.status === 401) { showLogin(); throw new Error("вход"); }
    if (!r.ok) throw new Error(String(r.status));
    const a = await r.json(); item.upload_id = a.upload_id; item.name = a.name; item.state = "ok";
  } catch (e) { item.state = "bad"; item.err = e.message; }
  renderPending();
}
function renderPending() {
  const box = $("pending"); box.textContent = "";
  for (const it of S.pending) {
    const c = el("div", "chip" + (it.state === "up" ? " up" : it.state === "bad" ? " bad" : ""));
    if (it.preview) { const i = el("img"); i.src = it.preview; c.append(i); }
    c.append(el("span", null, it.state === "bad" ? it.name + " — не загрузился (" + it.err + ")" : it.state === "up" ? it.name + " — загружаю…" : it.name));
    const x = el("button", null, "×"); x.title = "Убрать";
    x.onclick = () => { S.pending = S.pending.filter((p) => p !== it); if (it.preview) URL.revokeObjectURL(it.preview); renderPending(); };
    c.append(x); box.append(c);
  }
}
$("attach").onclick = () => $("file").click();
$("file").onchange = (ev) => { addFiles(ev.target.files); ev.target.value = ""; };
const cbox = document.querySelector(".cbox");
cbox.addEventListener("dragover", (ev) => { ev.preventDefault(); cbox.classList.add("drop"); });
cbox.addEventListener("dragleave", () => cbox.classList.remove("drop"));
cbox.addEventListener("drop", (ev) => { ev.preventDefault(); cbox.classList.remove("drop"); addFiles(ev.dataTransfer.files); });
$("input").addEventListener("paste", (ev) => {
  const files = [...(ev.clipboardData?.files || [])];
  if (files.length) { ev.preventDefault(); addFiles(files); }
});

// ---------- модель директора ----------
S.selection = null;
async function loadSelection() {
  if (!S.conv) return;
  try {
    const r = await api("/api/chat/model-selection?conversation_id=" + encodeURIComponent(S.conv));
    S.selection = r.selection; S.roles = r.roles || {}; S.cands = r.candidates || [];
    renderPanel();
    $("dir-model").value = r.selection.director_model || "";
    const dl = $("dir-models"); dl.textContent = "";
    for (const m of r.candidates) {
      const o = el("option"); o.value = m.model_id;
      const p = m.pricing || {};
      o.label = p.prompt === "0" && p.completion === "0" ? "бесплатно" : (p.prompt ? "$" + (Number(p.prompt) * 1e6).toFixed(2) + " / 1М вход" : "");
      dl.append(o);
    }
  } catch (_) { S.selection = null; }
}
$("dir-model").addEventListener("change", async (ev) => {
  const mid = ev.target.value.trim();
  if (!S.selection || mid === (S.selection.director_model || "")) return;
  const exists = [...$("dir-models").options].some((o) => o.value === mid);
  if (mid && !exists) { $("send-hint").textContent = "Такой модели нет в каталоге"; ev.target.value = S.selection.director_model || ""; return; }
  try {
    const r = await api("/api/chat/model-selection", { conversation_id: S.conv, selection: { ...S.selection, director_model: mid || null } });
    S.selection = r.selection; $("send-hint").textContent = "Директор: " + (mid || "по умолчанию");
  } catch (e) {
    $("send-hint").textContent = "Не сохранено: " + e.message; ev.target.value = S.selection.director_model || "";
  }
});

// ---------- кому: директору или совету ----------
S.to = "director";
for (const b of document.querySelectorAll(".seg button[data-to]")) b.onclick = () => {
  S.to = b.dataset.to;
  for (const x of document.querySelectorAll(".seg button[data-to]")) x.classList.toggle("on", x === b);
  $("input").placeholder = S.to === "council"
    ? "Вопрос совету моделей: три модели ответят независимо, судья вынесет решение"
    : "Сообщение директору. Enter — отправить, Shift+Enter — новая строка. Файлы — скрепкой, перетаскиванием или вставкой";
};

// ---------- новый проект ----------
$("new-project").onclick = () => { $("new-form").hidden = false; $("new-project").hidden = true; $("new-name").focus(); };
$("new-cancel").onclick = () => { $("new-form").hidden = true; $("new-project").hidden = false; $("new-err").textContent = ""; };
$("new-form").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const name = $("new-name").value.trim(); if (!name) return;
  try {
    const p = await api("/api/owner/projects", { name });
    $("new-name").value = ""; $("new-cancel").onclick();
    S.conv = null; localStorage.setItem("aisiConv", p.conversation_id);
    await loadConvs(); openConv(p.conversation_id);
    $("input").focus();
  } catch (e) { $("new-err").textContent = "Не создан: " + e.message; }
});

// ---------- отправка ----------
async function send() {
  const t = $("input").value.trim();
  if (S.pending.some((p) => p.state === "up")) { $("send-hint").textContent = "Дождись загрузки файлов"; return; }
  const uploads = S.pending.filter((p) => p.state === "ok").map((p) => p.upload_id);
  if ((!t && !uploads.length) || !S.conv || S.sending) return;
  S.sending = true; $("send").disabled = true; $("send-hint").textContent = "Отправляю…";
  try {
    await api("/api/chat/messages", { conversation_id: S.conv, text: t, uploads, to: S.to || "director" });
    $("input").value = ""; $("send-hint").textContent = "";
    for (const p of S.pending) if (p.preview) URL.revokeObjectURL(p.preview);
    S.pending = []; renderPending();
    S.lastSig = ""; await refresh();
  } catch (e) {
    $("send-hint").textContent = "Не отправилось: " + e.message;
  } finally { S.sending = false; $("send").disabled = false; }
}
$("send").onclick = send;
$("input").addEventListener("keydown", (ev) => {
  if (ev.key === "Enter" && !ev.shiftKey && !ev.isComposing) { ev.preventDefault(); send(); }
});
$("input").addEventListener("input", (ev) => { const t = ev.target; t.style.height = "auto"; t.style.height = Math.min(260, t.scrollHeight) + "px"; });

// ---------- правая панель ----------
async function loadTasks() { S.tasks = await api("/api/tasks"); }
function convTasks() {
  const parents = S.tasks.filter((t) => t.source === "director-circuit" && t.conversation_id === S.conv);
  return parents.sort((a, b) => String(b.updated_at).localeCompare(String(a.updated_at)));
}
function runningHere() { return convTasks().some((t) => t.status === "RUNNING"); }
function stepsOf(id) { return S.tasks.filter((t) => t.parent_task_id === id); }

const STATUS_RU = { RUNNING: "идёт", COMPLETED: "готово", DONE: "готово", WAITING: "ждёт", STOPPED: "остановлено", BLOCKED: "остановлено", FAILED: "ошибка" };
function badge(s) { return el("span", "st " + s, STATUS_RU[s] || s); }
const SUBSCRIPTIONS_USD = 880;  // 2 × Claude + 2 × Codex ≈ $220 each — цель: фабрика дешевле
function usd(x) { const n = Number(x || 0); return n === 0 ? "$0" : n < 0.01 ? "$" + n.toFixed(4) : "$" + n.toFixed(2); }
function perM(p) { const n = Number(p); return isFinite(n) ? (n === 0 ? "бесплатно" : "$" + (n * 1e6).toFixed(2) + "/1М") : "?"; }
const SOURCE_RU = { owner: "выбрал ты", director: "выбрал директор", jev_fallback: "запасной выбор (JEV)", factory: "фабрика", owner_fallback: "временная замена твоей модели" };

function renderPanel() {
  const p = $("panel"); p.textContent = "";
  const tasks = convTasks();
  if (S.tab === "process") return renderProcess(p, tasks);
  if (S.tab === "team") return renderTeam(p, tasks);
  if (S.tab === "spend") return renderSpend(p);
  if (S.tab === "protocol") return renderProtocol(p);
  if (S.tab === "memory") return renderMemory(p);
  if (S.tab === "graph") return renderGraph(p);
  if (S.tab === "judges") return renderJudges(p);
  const names = { judges: "Судьи", graph: "Граф знаний", protocol: "Протокол", memory: "Память" };
  p.append(el("div", "soon", "«" + names[S.tab] + "» — подключается следующими пакетами по утверждённому макету. Данные на сервере уже копятся."));
}

function renderProcess(p, tasks) {
  if (!tasks.length) { p.append(el("div", "soon", "В этом диалоге задач ещё нет. Как только директор возьмёт задачу, здесь появятся шаги, роли, модели и цена.")); return; }
  for (const t of tasks) {
    const c = el("div", "card");
    c.append(el("h4", null, t.title || t.task_id));
    const r = el("div", "row"); r.append(badge(t.status), el("span", null, t.operation || "")); c.append(r);
    const money = el("div", "money");
    money.append(el("b", null, usd(t.cost_usd)));
    const parts = [];
    if (t.image_cost_usd) parts.push("картинки " + usd(t.image_cost_usd));
    if (t.text_cost_usd) parts.push("тексты " + usd(t.text_cost_usd));
    if (parts.length) money.append(el("span", null, " · " + parts.join(" · ")));
    c.append(money);
    for (const im of t.images || []) {
      const d = el("div", "imgline");
      d.append(el("span", null, "🖼 генератор "), el("span", "mono", im.model || "?"), el("span", null, " · " + usd(im.cost_usd)));
      if (im.reason) d.append(el("div", "why", im.reason));
      c.append(d);
    }
    for (const s of stepsOf(t.task_id)) c.append(renderStep(s));
    p.append(c);
  }
}

function renderStep(s) {
  const box = el("details", "step " + s.status);
  const sum = el("summary");
  sum.append(el("b", null, s.title));
  const rr = el("div", "row"); rr.append(badge(s.status));
  if (s.factory_role && S.roles[s.factory_role]) rr.append(el("span", "tag", S.roles[s.factory_role]));
  if (s.model) rr.append(el("span", "mono", s.model));
  if (s.selection_source) rr.append(el("span", null, SOURCE_RU[s.selection_source] || s.selection_source));
  if (s.cost_usd) rr.append(el("span", "cost", usd(s.cost_usd)));
  sum.append(rr); box.append(sum);
  const body = el("div", "stepbody");
  const line = (k, v) => { const d = el("div", "kv"); d.append(el("span", null, k), el("span", null, v)); body.append(d); };
  if (s.selection_reason) line("Почему", s.selection_reason);
  if ((s.director_models || []).length) line("Предложил директор", s.director_models.join(" → "));
  if (s.prices) line("Цена модели", "вход " + perM(s.prices.prompt) + " · выход " + perM(s.prices.completion));
  line("Вызовов", String(s.calls || 0) + " · итого " + usd(s.cost_usd));
  for (const f of s.failures || []) line("Сбой", (f.model || "?") + " — " + ({ empty_final_answer: "пустой ответ" }[f.reason] || f.reason || "ошибка"));
  box.append(body);
  return box;
}

// ---------- Команда: модели на роли ----------
S.roles = {}; S.cands = []; S.pick = null;
function renderTeam(p, tasks) {
  const sel = S.selection || {};
  const pins = sel.role_models || {};
  const head = el("div", "card");
  head.append(el("h4", null, "Модели на роли"));
  head.append(el("div", "why", "Твой выбор главнее директора. Пустая роль — модели подбирает директор: самая дешёвая из тех, что проходят планку роли."));
  const lim = el("div", "row");
  lim.append(el("span", null, "Лимит на картинку, $"));
  const li = el("input", "num"); li.value = sel.max_image_usd || "0.05"; li.inputMode = "decimal";
  li.onchange = () => saveSelection({ ...sel, max_image_usd: li.value.trim() || null });
  lim.append(li); head.append(lim);
  p.append(head);
  for (const [key, title] of Object.entries(S.roles)) {
    const c = el("div", "card role");
    const top = el("div", "row");
    top.append(el("b", null, title));
    const chosen = pins[key] || [];
    top.append(el("span", chosen.length ? "tag own" : "tag", chosen.length ? "выбрал ты" : "подбирает директор"));
    const btn = el("button", "iconbtn", S.pick && S.pick.role === key ? "Закрыть" : "Выбрать");
    btn.onclick = () => { S.pick = S.pick && S.pick.role === key ? null : { role: key, models: [...chosen], filter: "fit", q: "" }; renderPanel(); };
    top.append(btn);
    c.append(top);
    for (const m of chosen) c.append(el("div", "mono", m + "  " + priceOf(m)));
    if (S.pick && S.pick.role === key) c.append(renderPicker(key));
    p.append(c);
  }
  // живая команда текущих задач
  const seen = new Map();
  for (const t of tasks) for (const s of stepsOf(t.task_id)) if (s.model) {
    const k = s.agent_role; const v = seen.get(k) || { role: k, models: new Set(), running: false, cost: 0 };
    v.models.add(s.model); v.running = v.running || s.status === "RUNNING"; v.cost += Number(s.cost_usd || 0); seen.set(k, v);
  }
  if (seen.size) {
    p.append(el("div", "navh", "СЕЙЧАС В ЭТОМ ПРОЕКТЕ"));
    for (const v of seen.values()) {
      const c = el("div", "card"); const r = el("div", "row");
      r.append(el("b", null, v.role), badge(v.running ? "RUNNING" : "DONE"), el("span", "cost", usd(v.cost)));
      c.append(r); for (const m of v.models) c.append(el("div", "mono", m)); p.append(c);
    }
  }
  p.append(el("div", "soon", "Остатки подписок Claude и Codex провайдеры не отдают — показываем только точные цифры: расходы фабрики во вкладке «Расходы»."));
}
function priceOf(mid) {
  const m = S.cands.find((x) => x.model_id === mid); const pr = (m && m.pricing) || {};
  return pr.prompt == null ? "" : perM(pr.prompt);
}
function renderPicker(role) {
  const pk = S.pick; const box = el("div", "picker");
  const chips = el("div", "row");
  for (const [f, label] of [["fit", "Проходят планку"], ["all", "Все"], ["free", "Бесплатные"], ["new", "Новые (60 дней)"], ["cheap", "Дешёвые ≤ $1/1М"]]) {
    const b = el("button", "chipf" + (pk.filter === f ? " on" : ""), label);
    b.onclick = () => { pk.filter = f; renderPanel(); }; chips.append(b);
  }
  box.append(chips);
  const q = el("input", "search"); q.placeholder = "поиск: claude, gpt, kimi, flux…"; q.value = pk.q;
  q.oninput = () => { pk.q = q.value; drawList(); }; box.append(q);
  const list = el("div", "mlist"); box.append(list);
  const now = Date.now() / 1000;
  function drawList() {
    list.textContent = "";
    let items = S.cands.filter((m) => m.source === "saved_catalogue");
    const free = (m) => m.pricing && Number(m.pricing.prompt) === 0 && Number(m.pricing.completion) === 0;
    if (pk.filter === "fit") items = items.filter((m) => (m.fits || []).includes(role)).sort((a, b) => Number((a.pricing || {}).prompt || 0) - Number((b.pricing || {}).prompt || 0));
    if (pk.filter === "free") items = items.filter(free);
    if (pk.filter === "new") items = items.filter((m) => m.created && now - m.created < 60 * 86400).sort((a, b) => b.created - a.created);
    if (pk.filter === "cheap") items = items.filter((m) => m.pricing && Number(m.pricing.prompt) * 1e6 <= 1).sort((a, b) => Number(a.pricing.prompt) - Number(b.pricing.prompt));
    const qq = pk.q.trim().toLowerCase(); if (qq) items = items.filter((m) => m.model_id.toLowerCase().includes(qq));
    for (const m of items.slice(0, 60)) {
      const on = pk.models.includes(m.model_id);
      const row = el("button", "mrow" + (on ? " on" : ""));
      const sk = m.skills || {}; const fits = (m.fits || []).includes(role);
      const score = sk.design_elo && role === "designer" ? "дизайн " + sk.design_elo : sk.intelligence != null ? "интеллект " + sk.intelligence : "без оценки";
      row.append(el("span", "mono", m.model_id), el("span", fits ? "fit" : "nofit", score + " · " + perM((m.pricing || {}).prompt)));
      row.onclick = () => {
        if (on) pk.models = pk.models.filter((x) => x !== m.model_id);
        else if (pk.models.length < 3) pk.models.push(m.model_id);
        drawList(); status.textContent = pk.models.length ? "Выбрано: " + pk.models.join(" → ") : "Ничего не выбрано";
      };
      list.append(row);
    }
    if (!items.length) list.append(el("div", "soon", "Ничего не найдено."));
  }
  const status = el("div", "why", pk.models.length ? "Выбрано: " + pk.models.join(" → ") : "Выбери до 3 моделей по порядку: первая основная, остальные запасные.");
  box.append(status);
  const act = el("div", "row");
  const save = el("button", "send", "Сохранить"); save.style.margin = "0";
  save.onclick = () => { const rm = { ...(S.selection.role_models || {}) }; if (pk.models.length) rm[role] = pk.models; else delete rm[role]; S.pick = null; saveSelection({ ...S.selection, role_models: rm }); };
  const auto = el("button", "iconbtn", "Пусть подбирает директор");
  auto.onclick = () => { const rm = { ...(S.selection.role_models || {}) }; delete rm[role]; S.pick = null; saveSelection({ ...S.selection, role_models: rm }); };
  act.append(save, auto); box.append(act);
  drawList();
  return box;
}
async function saveSelection(next) {
  try {
    const r = await api("/api/chat/model-selection", { conversation_id: S.conv, selection: next });
    S.selection = r.selection; $("send-hint").textContent = "Настройки команды сохранены";
  } catch (e) { $("send-hint").textContent = "Не сохранено: " + e.message; }
  renderPanel();
}

// ---------- Протокол ----------
S.proto = []; S.protoErr = null; S.protoOnlyBad = false;
async function loadProtocol() {
  if (!S.conv || S.tab !== "protocol") return;
  try { S.proto = await api("/api/protocol?conversation_id=" + encodeURIComponent(S.conv)); S.protoErr = null; }
  catch (e) { S.protoErr = e.message; }
}
function renderProtocol(p) {
  const head = el("div", "row");
  const only = el("button", "chipf" + (S.protoOnlyBad ? " on" : ""), "Только нарушения и сбои");
  only.onclick = () => { S.protoOnlyBad = !S.protoOnlyBad; renderPanel(); };
  const dl = el("button", "iconbtn", "Выгрузить");
  dl.onclick = async () => {
    const r = await fetch("/api/protocol.md?conversation_id=" + encodeURIComponent(S.conv), { headers: S.csrf ? { "X-CSRF-Token": S.csrf } : {} });
    const a = el("a"); a.href = URL.createObjectURL(await r.blob()); a.download = "protocol.md"; a.click();
  };
  head.append(only, dl); p.append(head);
  if (S.protoErr) { p.append(el("div", "soon", "Протокол не загрузился: " + S.protoErr)); return; }
  const items = S.proto.filter((e) => !S.protoOnlyBad || e.level === "bad" || e.level === "warn");
  if (!items.length) { p.append(el("div", "soon", "Записей пока нет. Здесь будет каждое решение директора: кто, что выбрал, почему и за сколько.")); return; }
  let cur = null, card = null;
  for (const e of items.slice().reverse()) {
    if (e.task_id !== cur) { cur = e.task_id; card = el("div", "card"); card.append(el("h4", null, e.task)); p.append(card); }
    const r = el("div", "pline " + e.level);
    r.append(el("span", "ptime", new Date(e.at).toLocaleTimeString("ru-RU", { hour: "2-digit", minute: "2-digit", second: "2-digit" })), el("span", null, e.text));
    card.append(r);
  }
}

// ---------- Память ----------
S.mem = null; S.memErr = null;
const KIND_RU = { decision: "Решение", constraint: "Правило", issue: "Проблема", next_step: "Следующий шаг" };
async function loadMemory() {
  if (!S.conv || S.tab !== "memory") return;
  try { S.mem = await api("/api/project-memory?conversation_id=" + encodeURIComponent(S.conv)); S.memErr = null; }
  catch (e) { S.memErr = e.message; }
}
async function addFact(kind, fact, title) {
  try { await api("/api/project-memory", { conversation_id: S.conv, kind, fact, title }); $("send-hint").textContent = "Записано в память проекта"; }
  catch (e) { $("send-hint").textContent = "Не записано: " + e.message; }
  await loadMemory(); renderPanel();
}
function renderMemory(p) {
  if (S.memErr) { p.append(el("div", "soon", "Память не загрузилась: " + S.memErr)); return; }
  if (!S.mem) { p.append(el("div", "soon", "Загружаю…")); return; }
  const m = S.mem;
  const st = el("div", "card");
  st.append(el("h4", null, "На чём остановились"));
  if (m.stopped) {
    const s = m.stopped;
    const r = el("div", "row"); r.append(badge(s.status), el("span", null, s.task)); st.append(r);
    if (s.done.length) st.append(el("div", "why", "Сделано: " + s.done.join(", ")));
    if (s.open.length) st.append(el("div", "why", "Не закончено: " + s.open.join(", ")));
    if (s.status !== "COMPLETED") st.append(el("div", "why", "Состояние: " + s.operation));
    st.append(el("div", "why", "Задач в проекте: " + s.tasks_total + " · потрачено всего " + usd(s.spent_total_usd)));
  } else st.append(el("div", "why", "Работы в проекте ещё не было."));
  p.append(st);

  const fc = el("div", "card");
  fc.append(el("h4", null, "Решения и правила проекта — директор читает их перед каждым планом"));
  for (const f of m.facts) {
    const d = el("div", "pline ok"); d.append(el("span", "ptime", KIND_RU[f.kind] || f.kind), el("span", null, f.fact)); fc.append(d);
  }
  if (!m.facts.length) fc.append(el("div", "why", "Пока пусто. Добавь то, что директор должен всегда учитывать: стиль, ограничения, принятые решения."));
  const form = el("div", "newform");
  const sel = el("select", "search"); for (const [k, v] of Object.entries(KIND_RU)) { const o = el("option", null, v); o.value = k; sel.append(o); }
  const ta = el("textarea", "search"); ta.rows = 2; ta.placeholder = "Например: логотипы только плоские, 2 цвета; бюджет задачи не больше $0.50";
  const add = el("button", "send", "Записать"); add.style.margin = "0";
  add.onclick = () => { const t = ta.value.trim(); if (t) addFact(sel.value, t); };
  form.append(sel, ta, add); fc.append(form);
  p.append(fc);

  const nc = el("div", "card");
  nc.append(el("h4", null, "Заметки шагов — пишутся автоматически после каждого шага"));
  for (const n of m.notes.slice(0, 15)) {
    const d = el("details", "step DONE"); const sm = el("summary");
    const who = n.by.replace(/^agent:/, "").split(":");
    sm.append(el("b", null, n.title), el("div", "row", (who[0] || "") + " · " + (who.slice(1).join(":") || "") + " · " + new Date(n.at).toLocaleString("ru-RU")));
    d.append(sm);
    const body = el("div", "stepbody"); body.append(el("div", "why", n.fact));
    const pin = el("button", "iconbtn", "Закрепить как решение"); pin.onclick = () => addFact("decision", n.fact.slice(0, 2000), n.title);
    body.append(pin); d.append(body); nc.append(d);
  }
  if (!m.notes.length) nc.append(el("div", "why", "Заметок пока нет."));
  p.append(nc);

  const fm = el("div", "card"); fm.append(el("h4", null, "Общая память фабрики"));
  for (const f of m.factory.slice(-10).reverse()) { const d = el("div", "pline"); d.append(el("span", "ptime", f.kind), el("span", null, f.title + ": " + f.fact)); fm.append(d); }
  if (!m.factory.length) fm.append(el("div", "why", "Общих правил фабрики пока не записано."));
  p.append(fm);
}

// ---------- Граф: «мозг» проекта ----------
S.graph = null; S.graphErr = null; S.gview = { yaw: 0.6, pitch: -0.25, zoom: 1, open: new Set(), sel: null, drag: null, auto: true };
const GCOLOR = { project: "#2FE3EE", task: "#8F66FF", step: "#5B8CFF", model: "#3BEA8C", file: "#FFA838", decision: "#FF5C6B" };
const GKIND = { project: "Проект", task: "Задача", step: "Шаг", model: "Модель", file: "Результат", decision: "Решение/правило" };
async function loadGraph() {
  if (!S.conv || S.tab !== "graph") return;
  try { S.graph = await api("/api/project-graph?conversation_id=" + encodeURIComponent(S.conv)); S.graphErr = null; layoutGraph(); }
  catch (e) { S.graphErr = e.message; }
}
function layoutGraph() {
  const g = S.graph; if (!g) return;
  const by = Object.fromEntries(g.nodes.map((n) => [n.id, n]));
  const tasks = g.nodes.filter((n) => n.kind === "task"), facts = g.nodes.filter((n) => n.kind === "decision");
  const models = g.nodes.filter((n) => n.kind === "model");
  const sph = (i, n, r) => { const y = 1 - (2 * (i + 0.5)) / Math.max(n, 1), rad = Math.sqrt(1 - y * y), th = i * 2.39996; return [Math.cos(th) * rad * r, y * r, Math.sin(th) * rad * r]; };
  by.project.p = [0, 0, 0];
  tasks.forEach((t, i) => { t.p = sph(i, tasks.length, 150); });
  facts.forEach((f, i) => { const a = (i / Math.max(facts.length, 1)) * Math.PI * 2; f.p = [Math.cos(a) * 70, Math.sin(a) * 70 * 0.4, Math.sin(a) * 70]; });
  models.forEach((m, i) => { m.p = sph(i, models.length, 270); });
  for (const t of tasks) {
    const kids = g.nodes.filter((n) => n.parent === t.id);
    const len = Math.hypot(...t.p) || 1, dir = t.p.map((v) => v / len);
    kids.forEach((k, i) => {
      const a = (i / Math.max(kids.length, 1)) * Math.PI * 2;
      const side = [dir[1] * Math.cos(a) - dir[2] * Math.sin(a), Math.sin(a) * 0.9, dir[0] * Math.cos(a)];
      k.p = [t.p[0] + dir[0] * 55 + side[0] * 38, t.p[1] + dir[1] * 55 + side[1] * 38, t.p[2] + dir[2] * 55 + side[2] * 38];
    });
  }
  g.by = by;
}
function graphVisible() {
  const g = S.graph, open = S.gview.open;
  const vis = new Set(g.nodes.filter((n) => ["project", "task", "decision"].includes(n.kind) || (n.parent && open.has(n.parent))).map((n) => n.id));
  for (const e of g.edges) if (e.kind === "used" && vis.has(e.from)) vis.add(e.to);
  return vis;
}
function renderGraph(p) {
  if (S.graphErr) { p.append(el("div", "soon", "Граф не загрузился: " + S.graphErr)); return; }
  if (!S.graph) { p.append(el("div", "soon", "Строю граф…")); loadGraph().then(() => { S.panelSig = null; renderPanel(); }); return; }
  const g = S.graph;
  const head = el("div", "row");
  head.append(el("span", null, g.counts.tasks + " задач · " + g.counts.nodes + " узлов · " + g.counts.edges + " связей"));
  const all = el("button", "chipf", S.gview.open.size ? "Свернуть всё" : "Раскрыть всё");
  all.onclick = () => { if (S.gview.open.size) S.gview.open.clear(); else g.nodes.filter((n) => n.kind === "task").forEach((n) => S.gview.open.add(n.id)); S.panelSig = null; renderPanel(); };
  head.append(all); p.append(head);
  const legend = el("div", "row");
  for (const [k, v] of Object.entries(GKIND)) { const s = el("span", "glegend"); s.style.setProperty("--c", GCOLOR[k]); s.textContent = v; legend.append(s); }
  p.append(legend);
  const cv = el("canvas", "brain"); p.append(cv);
  const info = el("div", "card ginfo"); p.append(info);
  p.append(el("div", "why", "Тяни — вращать, колесо — приблизить, нажатие на задачу — раскрыть её шаги, модели и результаты."));
  const v = S.gview;
  function proj(pt, w, h) {
    const [x, y, z] = pt, cy = Math.cos(v.yaw), sy = Math.sin(v.yaw), cp = Math.cos(v.pitch), sp = Math.sin(v.pitch);
    const x1 = x * cy - z * sy, z1 = x * sy + z * cy, y1 = y * cp - z1 * sp, z2 = y * sp + z1 * cp;
    const f = 600 / (600 + z2) * v.zoom * Math.min(w, h) / 640;
    return [w / 2 + x1 * f, h / 2 + y1 * f, z2, f];
  }
  function draw() {
    if (!cv.isConnected) return;
    const dpr = window.devicePixelRatio || 1, w = cv.clientWidth, h = cv.clientHeight;
    if (cv.width !== w * dpr) { cv.width = w * dpr; cv.height = h * dpr; }
    const c = cv.getContext("2d"); c.setTransform(dpr, 0, 0, dpr, 0, 0); c.clearRect(0, 0, w, h);
    const vis = graphVisible(), P = {};
    for (const n of g.nodes) if (vis.has(n.id) && n.p) P[n.id] = proj(n.p, w, h);
    const core = P.project;
    const glow = c.createRadialGradient(core[0], core[1], 0, core[0], core[1], 120 * core[3]);
    glow.addColorStop(0, "rgba(47,227,238,.35)"); glow.addColorStop(1, "rgba(47,227,238,0)");
    c.fillStyle = glow; c.beginPath(); c.arc(core[0], core[1], 120 * core[3], 0, 7); c.fill();
    for (const e of g.edges) {
      const a = P[e.from], b = P[e.to]; if (!a || !b) continue;
      const depth = Math.max(0.12, Math.min(0.7, 0.45 - (a[2] + b[2]) / 1200));
      c.strokeStyle = e.kind === "depends_on" ? "rgba(255,168,56," + depth + ")" : e.kind === "used" ? "rgba(59,234,140," + depth * 0.7 + ")" : "rgba(143,166,192," + depth + ")";
      c.lineWidth = e.kind === "contains" ? 1.2 : 0.8;
      const mx = (a[0] + b[0]) / 2 + (core[0] - (a[0] + b[0]) / 2) * 0.18, my = (a[1] + b[1]) / 2 + (core[1] - (a[1] + b[1]) / 2) * 0.18;
      c.beginPath(); c.moveTo(a[0], a[1]); c.quadraticCurveTo(mx, my, b[0], b[1]); c.stroke();
    }
    const order = Object.entries(P).sort((x, y) => y[1][2] - x[1][2]);
    for (const [id, q] of order) {
      const n = g.by[id], r = ({ project: 16, task: 8, step: 5, model: 4, file: 5, decision: 6 })[n.kind] * Math.max(0.6, q[3]);
      const bad = n.status === "STOPPED" || n.status === "BLOCKED";
      c.fillStyle = bad ? "#FF5C6B" : GCOLOR[n.kind]; c.globalAlpha = Math.max(0.35, Math.min(1, 1 - q[2] / 500));
      c.beginPath(); c.arc(q[0], q[1], r, 0, 7); c.fill();
      if (v.sel === id) { c.strokeStyle = "#fff"; c.lineWidth = 2; c.stroke(); }
      if (n.kind === "task" && v.open.has(id)) { c.strokeStyle = GCOLOR.task; c.lineWidth = 1; c.beginPath(); c.arc(q[0], q[1], r + 4, 0, 7); c.stroke(); }
      c.globalAlpha = 1;
      if (["project", "task"].includes(n.kind) || v.sel === id || n.kind === "decision") {
        c.fillStyle = "#C3D2E3"; c.font = (n.kind === "project" ? "600 13px " : "11px ") + "Inter, system-ui";
        const t = n.label.length > 34 ? n.label.slice(0, 33) + "…" : n.label; c.fillText(t, q[0] + r + 4, q[1] + 4);
      }
    }
    cv._P = P;
    if (v.auto && !v.drag) v.yaw += 0.0025;
    requestAnimationFrame(draw);
  }
  function showInfo(id) {
    info.textContent = ""; const n = g.by[id]; if (!n) return;
    info.append(el("h4", null, GKIND[n.kind] + ": " + n.label));
    const r = el("div", "row");
    if (n.status) r.append(badge(n.status === "COMPLETED" ? "DONE" : n.status));
    if (n.factory_role && S.roles[n.factory_role]) r.append(el("span", "tag", S.roles[n.factory_role]));
    if (n.cost_usd != null) r.append(el("span", "cost", usd(n.cost_usd)));
    info.append(r);
    const links = g.edges.filter((e) => e.from === id || e.to === id).length;
    info.append(el("div", "why", "Связей: " + links + (n.at ? " · обновлено " + new Date(n.at).toLocaleString("ru-RU") : "")));
  }
  cv.addEventListener("pointerdown", (ev) => { v.drag = { x: ev.clientX, y: ev.clientY, moved: false }; v.auto = false; cv.setPointerCapture(ev.pointerId); });
  cv.addEventListener("pointermove", (ev) => {
    if (!v.drag) return; const dx = ev.clientX - v.drag.x, dy = ev.clientY - v.drag.y;
    if (Math.abs(dx) + Math.abs(dy) > 3) v.drag.moved = true;
    v.yaw += dx * 0.006; v.pitch = Math.max(-1.4, Math.min(1.4, v.pitch + dy * 0.006)); v.drag.x = ev.clientX; v.drag.y = ev.clientY;
  });
  cv.addEventListener("pointerup", (ev) => {
    const moved = v.drag && v.drag.moved; v.drag = null; if (moved) return;
    const rect = cv.getBoundingClientRect(), x = ev.clientX - rect.left, y = ev.clientY - rect.top;
    let best = null, bd = 18;
    for (const [id, q] of Object.entries(cv._P || {})) { const d = Math.hypot(q[0] - x, q[1] - y); if (d < bd) { bd = d; best = id; } }
    if (!best) return;
    v.sel = best; showInfo(best);
    if (g.by[best].kind === "task") { if (v.open.has(best)) v.open.delete(best); else v.open.add(best); }
  });
  cv.addEventListener("wheel", (ev) => { ev.preventDefault(); v.zoom = Math.max(0.4, Math.min(3, v.zoom * (ev.deltaY < 0 ? 1.1 : 0.9))); }, { passive: false });
  if (v.sel) showInfo(v.sel); else info.append(el("div", "why", "Выбери узел, чтобы увидеть детали."));
  requestAnimationFrame(draw);
}

// ---------- Судьи: решения совета ----------
S.council = []; S.councilErr = null;
async function loadCouncil() {
  if (!S.conv || S.tab !== "judges") return;
  try { S.council = await api("/api/council?conversation_id=" + encodeURIComponent(S.conv)); S.councilErr = null; }
  catch (e) { S.councilErr = e.message; }
}
function renderJudges(p) {
  p.append(el("div", "why", "Совет моделей: три модели от разных провайдеров отвечают независимо, судья сводит доводы и выносит решение. Созвать: переключатель «Совету моделей» в поле ввода."));
  if (S.councilErr) { p.append(el("div", "soon", "Не загрузилось: " + S.councilErr)); return; }
  const running = convTasks().filter((t) => t.task_id.includes("-council-") && t.status === "RUNNING");
  for (const t of running) { const c = el("div", "card"); c.append(el("h4", null, t.title), el("div", "row", t.operation)); p.append(c); }
  if (!S.council.length && !running.length) { p.append(el("div", "soon", "Решений совета в этом проекте ещё нет.")); return; }
  for (const s of S.council) {
    const c = el("div", "card");
    c.append(el("h4", null, s.question));
    for (const a of s.members) {
      const d = el("div", "pline " + (a.error ? "bad" : ""));
      const conf = typeof a.confidence === "number" ? " · уверенность " + Math.round(a.confidence * 100) + "%" : "";
      const body = el("span");
      if (a.error) body.textContent = "не ответил";
      else {
        body.append(el("b", null, a.position));
        body.append(el("div", "why", (a.reasons || []).slice(0, 4).join(" · ")));
        body.append(el("div", "row", a.model + conf + (a.cost_usd != null ? " · " + usd(a.cost_usd) : "")));
      }
      d.append(el("span", "ptime", a.model.split("/").pop().slice(0, 12)), body);
      c.append(d);
    }
    const j = s.judge || {};
    const v = el("div", "pline ok"); v.append(el("span", "ptime", "судья"), el("span", null, (j.tally ? "[" + j.tally + "] " : "") + (j.decision || "")));
    c.append(v);
    if (j.why) c.append(el("div", "why", j.why));
    if (j.dissent) c.append(el("div", "why", "Особое мнение: " + j.dissent));
    c.append(el("div", "row", "Судья " + (j.model || "") + " · стоимость " + usd(s.cost_usd)));
    p.append(c);
  }
}

// ---------- Расходы ----------
function renderSpend(p) {
  const month = new Date().toISOString().slice(0, 7);
  const parents = S.tasks.filter((t) => t.source === "director-circuit" && String(t.updated_at || "").startsWith(month));
  const total = parents.reduce((a, t) => a + Number(t.cost_usd || 0), 0);
  const c = el("div", "card");
  c.append(el("h4", null, "Фабрика за этот месяц"));
  const big = el("div", "money"); big.append(el("b", null, usd(total)), el("span", null, " из " + "$" + SUBSCRIPTIONS_USD + " (4 подписки)")); c.append(big);
  const bar = el("div", "bar"); const fill = el("i"); fill.style.width = Math.min(100, total / SUBSCRIPTIONS_USD * 100) + "%"; bar.append(fill); c.append(bar);
  c.append(el("div", "why", total <= SUBSCRIPTIONS_USD ? "Дешевле подписок на " + usd(SUBSCRIPTIONS_USD - total) + "." : "Дороже подписок на " + usd(total - SUBSCRIPTIONS_USD) + " — разберёмся, что съело деньги."));
  p.append(c);
  const by = new Map();
  for (const t of parents) by.set(t.conversation_id, (by.get(t.conversation_id) || 0) + Number(t.cost_usd || 0));
  const list = el("div", "card"); list.append(el("h4", null, "По проектам"));
  for (const [cid, sum] of [...by.entries()].sort((a, b) => b[1] - a[1])) {
    const conv = S.convs.find((x) => x.conversation_id === cid);
    const r = el("div", "row"); r.append(el("span", null, conv ? convLabel(conv) : cid), el("span", "cost", usd(sum))); list.append(r);
  }
  if (!by.size) list.append(el("div", "soon", "В этом месяце задач с расходами ещё не было."));
  p.append(list);
  p.append(el("div", "soon", "Считаются фактические списания OpenRouter по каждому вызову и картинке. Задачи до сегодняшнего обновления без цены — для них цена не записывалась."));
}

$("tabs").addEventListener("click", (ev) => {
  const b = ev.target.closest("button[data-tab]"); if (!b) return;
  S.tab = b.dataset.tab; if (S.tab === "protocol") loadProtocol().then(renderPanel); if (S.tab === "memory") loadMemory().then(renderPanel); if (S.tab === "graph") { S.graph = null; } if (S.tab === "judges") loadCouncil().then(renderPanel);
  for (const x of document.querySelectorAll("#tabs button[data-tab]")) x.classList.toggle("on", x === b);
  renderPanel();
});
$("widen").onclick = () => { $("aside").classList.toggle("wide"); };
$("nav-toggle").onclick = () => $("nav").classList.toggle("open");
$("panel-toggle").onclick = () => $("aside").classList.toggle("open");

// ---------- цикл ----------
let timer = null;
async function refresh() {
  try {
    await loadTasks();
    await loadMsgs();
    await loadProtocol();
    await loadMemory();
    await loadCouncil();
    if (S.tab === "graph" && convTasks().some((t) => t.status === "RUNNING")) await loadGraph();
    // Re-render the panel only when its data changed, and never under the owner's hands:
    // an open step, a focused field or an open model picker stay as they are.
    const panel = $("panel");
    const busy = panel.contains(document.activeElement) || panel.querySelector("details[open]") || S.pick;
    const sig = S.tab + "|" + JSON.stringify(convTasks().map((t) => [t.task_id, t.status, t.cost_usd, t.updated_at]))
      + "|" + S.proto.length + "|" + S.council.length + "|" + JSON.stringify(S.mem && [S.mem.facts.length, S.mem.notes.length, S.mem.stopped && S.mem.stopped.status]);
    if (sig !== S.panelSig && !busy) { S.panelSig = sig; renderPanel(); }
    if (runningHere() !== (document.querySelector(".working") !== null)) renderFeed();
  } catch (_) { /* статус связи уже показан */ }
}
async function start() {
  $("login").hidden = true; $("app").hidden = false;
  try { await loadTasks(); } catch (_) {}
  await loadConvs();
  if (timer) clearInterval(timer);
  timer = setInterval(() => { refresh(); }, 3000);
  setInterval(() => { loadConvs().catch(() => {}); }, 15000);
}
(async () => {
  try {
    const s = await authStatus();
    if (s.auth_enabled && !s.authenticated) showLogin(); else { showMe(s); start(); }
  } catch (_) { showLogin(); }
})();

// Телефон: короткая подсказка в поле ввода
(function () {
  const input = document.getElementById("input");
  if (input && window.matchMedia("(max-width:900px)").matches) input.placeholder = "Сообщение директору…";
})();
