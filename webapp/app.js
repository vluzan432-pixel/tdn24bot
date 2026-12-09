/* app.js — клієнт Telegram Mini App для бота розкладу та практики */

const tg = window.Telegram?.WebApp;
if (tg) {
  tg.ready();
  tg.expand();
}

const state = {
  boot: null,
  tab: "schedule",
  studySub: "session",
  practiceSub: "diary",
  adminSub: "general",
  selectedDate: null,
  dayData: null,
  upcomingWeek: 0,
  searchQuery: "",
  importPreview: null,
  aiWizard: { step: 0, date: "", raw: "", questions: [], answers: "", draft: null },
  att: { group: "", date: "", data: null, lessonId: "" },
};

const MONTH_UA = [
  "", "Січень", "Лютий", "Березень", "Квітень", "Травень", "Червень",
  "Липень", "Серпень", "Вересень", "Жовтень", "Листопад", "Грудень",
];

// ------------------------------------------------------------------ утиліти

function esc(s) {
  return String(s ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function haptic(type = "light") {
  try { tg?.HapticFeedback?.impactOccurred(type); } catch (_) {}
}

let _toastTimer = null;
function toast(msg, duration = 2600) {
  const el = document.getElementById("toast");
  el.textContent = msg;
  el.classList.remove("hidden");
  clearTimeout(_toastTimer);
  _toastTimer = setTimeout(() => el.classList.add("hidden"), duration);
}

function openModal(title, htmlContent) {
  document.getElementById("modal-title").textContent = title;
  document.getElementById("modal-body").innerHTML = htmlContent;
  document.getElementById("modal-backdrop").classList.remove("hidden");
}

function closeModal() {
  document.getElementById("modal-backdrop").classList.add("hidden");
}

function openExternal(url) {
  if (!url) return;
  if (tg?.openLink) tg.openLink(url);
  else window.open(url, "_blank");
}

function addDays(iso, delta) {
  const [y, m, d] = iso.split("-").map(Number);
  const dt = new Date(Date.UTC(y, m - 1, d + delta));
  return dt.toISOString().slice(0, 10);
}

function hasPerm(perm) {
  return Boolean(state.boot?.is_owner || state.boot?.permissions?.includes(perm));
}

// Індивідуальний кеш по користувачу (RAM + localStorage) для миттєвого відкриття вкладок
const CACHE_NS = "tdn24_c2_" + (tg?.initDataUnsafe?.user?.id || "anon") + ":";
const _memCache = new Map();
const _inFlight = new Map();

function cacheGet(key) {
  let item = _memCache.get(key);
  if (item) return item;
  try {
    const raw = localStorage.getItem(CACHE_NS + key);
    if (raw) {
      item = JSON.parse(raw);
      _memCache.set(key, item);
      return item;
    }
  } catch (_) {}
  return null;
}

function cacheSet(key, data) {
  const item = { data, ts: Date.now() };
  _memCache.set(key, item);
  try {
    localStorage.setItem(CACHE_NS + key, JSON.stringify(item));
  } catch (_) {
    // Якщо localStorage переповнений — чистимо старі записи нашого префікса
    try {
      for (let i = localStorage.length - 1; i >= 0; i--) {
        const k = localStorage.key(i);
        if (k && k.startsWith(CACHE_NS)) localStorage.removeItem(k);
      }
      localStorage.setItem(CACHE_NS + key, JSON.stringify(item));
    } catch (_) {}
  }
}

function cacheInvalidate(...prefixes) {
  const match = k => !prefixes.length || prefixes.some(p => k.startsWith(p));
  for (const k of Array.from(_memCache.keys())) {
    if (match(k)) _memCache.delete(k);
  }
  try {
    for (let i = localStorage.length - 1; i >= 0; i--) {
      const full = localStorage.key(i);
      if (full && full.startsWith(CACHE_NS)) {
        const shortKey = full.slice(CACHE_NS.length);
        if (match(shortKey)) localStorage.removeItem(full);
      }
    }
  } catch (_) {}
}

function _invalidateByWritePath(path) {
  if (path.startsWith("/api/group")) cacheInvalidate();
  else if (path.startsWith("/api/notes")) cacheInvalidate("/api/day", "/api/notes");
  else if (path.startsWith("/api/individual")) cacheInvalidate("/api/individual", "/api/day", "/api/calendar");
  else if (path.startsWith("/api/materials")) cacheInvalidate("/api/materials");
  else if (path.startsWith("/api/edit")) cacheInvalidate("/api/day", "/api/edit", "/api/calendar");
  else if (path.startsWith("/api/settings") || path.startsWith("/api/profile")) cacheInvalidate("/api/bootstrap");
  else if (path.startsWith("/api/practice/entries") || path.startsWith("/api/practice/photos")) cacheInvalidate("/api/practice/entries");
  else if (path.startsWith("/api/practice/reminders")) cacheInvalidate("/api/bootstrap");
  else if (path.startsWith("/api/admin/")) cacheInvalidate("/api/admin/", "/api/bootstrap", "/api/practice/news");
}

async function api(path, opts = {}) {
  const method = (opts.method || "GET").toUpperCase();
  const headers = Object.assign({}, opts.headers || {});
  if (tg?.initData) headers["X-Telegram-Init-Data"] = tg.initData;
  if (opts.json !== undefined) {
    headers["Content-Type"] = "application/json";
    opts.body = JSON.stringify(opts.json);
  }
  const res = await fetch(path, { method, headers, body: opts.body });
  const data = await res.json().catch(() => ({ ok: false, error: `HTTP ${res.status}` }));
  if (!res.ok || !data.ok) {
    throw new Error(data.error || `Помилка запиту (${res.status})`);
  }
  if (method !== "GET") {
    _invalidateByWritePath(path);
  }
  return data;
}

async function apiCached(path, { ttl = 300000, staleAfter = 25000, onFresh = null } = {}) {
  const cached = cacheGet(path);
  const now = Date.now();
  const fetchFresh = () => {
    if (_inFlight.has(path)) return _inFlight.get(path);
    const p = api(path).then(fresh => {
      const prevStr = cached ? JSON.stringify(cached.data) : null;
      cacheSet(path, fresh);
      if (onFresh && prevStr !== JSON.stringify(fresh)) {
        try { onFresh(fresh); } catch (_) {}
      }
      return fresh;
    }).finally(() => _inFlight.delete(path));
    _inFlight.set(path, p);
    return p;
  };

  if (cached && (now - cached.ts) < ttl) {
    if ((now - cached.ts) > staleAfter) {
      fetchFresh().catch(() => {});
    }
    return cached.data;
  }
  return await fetchFresh();
}

function prefetchCommon() {
  if (!state.boot?.registered) return;
  const tomorrow = addDays(state.boot.today, 1);
  setTimeout(() => {
    apiCached(`/api/day?date=${encodeURIComponent(tomorrow)}`).catch(() => {});
    apiCached("/api/practice/entries").catch(() => {});
    apiCached("/api/session").catch(() => {});
  }, 350);
}

// ------------------------------------------------------------------ старт

async function init() {
  try {
    state.boot = await apiCached("/api/bootstrap", {
      ttl: 600000,
      staleAfter: 30000,
      onFresh: fresh => {
        state.boot = fresh;
        updateChrome();
        if (fresh.is_any_admin) document.getElementById("nav-admin").classList.remove("hidden");
      },
    });
    if (!state.selectedDate) state.selectedDate = state.boot.today;
    state.att.date = state.att.date || state.boot.today;
    state.att.group = state.att.group || state.boot.group || state.boot.groups[0] || "";
    updateChrome();
    if (!state.boot.registered) {
      renderOnboarding();
    } else {
      document.getElementById("bottom-nav").classList.remove("hidden");
      if (state.boot.is_any_admin) {
        document.getElementById("nav-admin").classList.remove("hidden");
      }
      await renderCurrentTab();
      prefetchCommon();
    }
  } catch (err) {
    document.getElementById("view-root").innerHTML = `
      <div class="card">
        <div class="card-title">⚠️ Не вдалося запустити Mini App</div>
        <p class="muted">${esc(err.message)}</p>
        <p class="muted">Відкрий додаток через кнопку в Telegram-боті або скористайся командою <b>/classic</b> для класичних кнопок.</p>
        <button class="btn btn-full" onclick="init()">Спробувати ще раз</button>
      </div>`;
  }
}

function updateChrome() {
  const pill = document.getElementById("group-pill");
  if (state.boot?.group) {
    pill.classList.remove("hidden");
    document.getElementById("group-pill-label").textContent = state.boot.group;
  } else {
    pill.classList.add("hidden");
  }
  const titles = {
    schedule: ["📅 Розклад", state.boot?.group ? `Група ${state.boot.group}` : "Обери групу"],
    study: ["🎓 Навчання", "Сесія, індивідуальні, матеріали"],
    practice: ["🎼 Практика", "Щоденник, ШІ-звіт, документи"],
    profile: ["⚙️ Профіль і налаштування", `ID: ${state.boot?.chat_id || ""}`],
    admin: ["🛠 Панель керування", state.boot?.is_owner ? "Головний адмін" : "Адміністратор"],
  };
  const [t, s] = titles[state.tab] || ["Розклад", ""];
  document.getElementById("header-title").textContent = t;
  document.getElementById("header-sub").textContent = s;
}

function renderOnboarding() {
  document.getElementById("header-title").textContent = "Вітаємо!";
  document.getElementById("header-sub").textContent = "Обери свою групу для старту";
  const btns = (state.boot.groups || []).map(g =>
    `<button class="btn btn-full" style="margin-bottom:8px" onclick="selectGroup('${esc(g)}')">${esc(g)}</button>`
  ).join("");
  document.getElementById("view-root").innerHTML = `
    <div class="card">
      <div class="card-title">👥 Обери свою групу</div>
      <p class="muted" style="margin-bottom:14px">Розклад, нагадування та матеріали прив'язуються до твоєї групи. Змінити групу можна будь-коли.</p>
      ${btns}
    </div>`;
}

function openGroupPicker() {
  const btns = (state.boot.groups || []).map(g => `
    <button class="btn btn-full ${g === state.boot.group ? "" : "btn-sec"}" style="margin-bottom:8px"
      onclick="selectGroup('${esc(g)}')">
      ${g === state.boot.group ? "✅ " : ""}${esc(g)}
    </button>`).join("");
  openModal("Обери групу", btns);
}

async function selectGroup(group) {
  try {
    await api("/api/group", { method: "POST", json: { group } });
    closeModal();
    haptic("medium");
    toast(`Групу змінено на ${group}`);
    await init();
  } catch (e) {
    toast(e.message);
  }
}

async function switchTab(tab) {
  haptic("light");
  state.tab = tab;
  document.querySelectorAll(".nav-item").forEach(b => b.classList.toggle("active", b.dataset.tab === tab));
  updateChrome();
  await renderCurrentTab();
}

async function renderCurrentTab() {
  const root = document.getElementById("view-root");
  const cacheHint = {
    schedule: `/api/day?date=${encodeURIComponent(state.selectedDate || "")}`,
    study: state.studySub === "session" ? "/api/session" : (state.studySub === "individual" ? "/api/individual" : (state.studySub === "materials" ? "/api/materials" : null)),
    practice: state.practiceSub === "diary" ? "/api/practice/entries" : (state.practiceSub === "news" ? "/api/practice/news" : "instant"),
    profile: "instant",
    admin: "/api/admin/overview",
  }[state.tab];
  if (cacheHint !== "instant" && (!cacheHint || !cacheGet(cacheHint))) {
    root.innerHTML = `<div class="loader-wrap"><div class="spinner"></div></div>`;
  }
  try {
    if (state.tab === "schedule") await renderScheduleTab();
    else if (state.tab === "study") await renderStudyTab();
    else if (state.tab === "practice") await renderPracticeTab();
    else if (state.tab === "profile") await renderProfileTab();
    else if (state.tab === "admin") await renderAdminTab();
  } catch (e) {
    root.innerHTML = `<div class="card"><div class="card-title">⚠️ Помилка</div><p class="muted">${esc(e.message)}</p></div>`;
  }
}

// ================================================================== РОЗКЛАД

async function renderScheduleTab() {
  const dayUrl = `/api/day?date=${encodeURIComponent(state.selectedDate)}`;
  const data = await apiCached(dayUrl, { onFresh: () => { if (state.tab === "schedule") renderScheduleTab(); } });
  state.dayData = data;
  const isToday = data.date === state.boot.today;

  let html = `
    <div class="day-nav">
      <button class="btn btn-sec btn-sm" onclick="shiftDay(-1)">◀</button>
      <div class="day-nav-center" onclick="openCalendarModal()">
        <div class="day-nav-date">${esc(data.day_name)}, ${esc(data.display_date)}</div>
        <div class="day-nav-sub">${isToday ? "Сьогодні · " : ""}Натисни для календаря 📆</div>
      </div>
      <button class="btn btn-sec btn-sm" onclick="shiftDay(1)">▶</button>
    </div>
    <div class="btn-row" style="margin-bottom:10px">
      ${!isToday ? `<button class="btn btn-sec btn-sm" onclick="goToday()">📅 Сьогодні</button>` : ""}
      <button class="btn btn-sec btn-sm" onclick="openSearchModal()">🔍 Пошук</button>
      <button class="btn btn-sec btn-sm" onclick="openAllNotesModal()">📝 Усі нотатки</button>
    </div>`;

  if (!data.entries.length) {
    html += `<div class="card empty-state"><div class="big-ico">🎉</div><div>На цей день пар немає</div></div>`;
  } else {
    html += data.entries.map((e, idx) => renderLessonCard(e, idx)).join("");
  }

  document.getElementById("view-root").innerHTML = html;
}

function renderLessonCard(e, idx) {
  const cls = ["lesson-card"];
  if (e.cancelled) cls.push("cancelled");
  else if (e.source === "session") cls.push("session");
  else if (e.source === "individual") cls.push("individual");
  else if (e.changed) cls.push("changed");

  const badgeLabel = e.source === "individual"
    ? "🎓 Індивідуальне"
    : e.source === "session"
      ? `🧾 ${esc(e.kind || "Сесія")}`
      : `Пара ${esc(e.pair || "•")}`;

  const notesHtml = (e.notes || []).map(n => `
    <div class="note-pill">
      <span>📝 ${esc(n.text)}</span>
      <span style="white-space:nowrap">
        <button class="icon-btn" style="width:26px;height:26px;font-size:12px" onclick="openEditNoteModal(${n.id}, '${esc(n.text).replace(/'/g, "\\'")}')">✏️</button>
        <button class="icon-btn" style="width:26px;height:26px;font-size:12px" onclick="deleteNote(${n.id})">🗑</button>
      </span>
    </div>`).join("");

  return `
    <div class="${cls.join(" ")}">
      <div class="lesson-meta">
        <span><b>${badgeLabel}</b> · 🕐 ${esc(e.time || "—")}</span>
        ${e.cancelled ? `<span class="badge badge-danger">Скасовано</span>` : (e.changed ? `<span class="badge badge-ok">Змінено</span>` : "")}
      </div>
      <div class="lesson-subject">${esc(e.subject || "")} ${e.note ? `<span class="muted">(${esc(e.note)})</span>` : ""}</div>
      ${e.type_line ? `<div class="lesson-detail">${esc(e.type_line)}</div>` : ""}
      ${e.teacher ? `<div class="lesson-detail">👤 ${esc(e.teacher)}</div>` : ""}
      ${e.room ? `<div class="lesson-detail">📍 ${esc(e.room)}</div>` : ""}
      ${notesHtml ? `<div class="lesson-notes">${notesHtml}</div>` : ""}
      <div class="lesson-actions">
        ${e.zoom ? `<button class="btn btn-sm" onclick="openZoomModal(${idx})">🎥 Zoom</button>` : ""}
        <button class="btn btn-sec btn-sm" onclick="openAddNoteModal(${idx})">➕ Нотатка</button>
      </div>
    </div>`;
}

async function shiftDay(delta) {
  haptic("light");
  state.selectedDate = addDays(state.selectedDate, delta);
  await renderScheduleTab();
}

async function goToday() {
  haptic("light");
  state.selectedDate = state.boot.today;
  await renderScheduleTab();
}

function openZoomModal(idx) {
  const e = state.dayData?.entries?.[idx];
  if (!e?.zoom) return;
  const z = e.zoom;
  openModal(`🎥 Zoom · ${e.subject || "Пара"}`, `
    <p><b>Викладач:</b> ${esc(e.teacher || z.surname)}</p>
    ${z.id ? `<p><b>ID конференції:</b> <code>${esc(z.id)}</code></p>` : ""}
    ${z.passcode ? `<p><b>Код доступу:</b> <code>${esc(z.passcode)}</code></p>` : ""}
    <button class="btn btn-full" onclick="openExternal('${esc(z.link)}')">Відкрити Zoom ↗</button>
  `);
}

function openAddNoteModal(idx) {
  const e = state.dayData?.entries?.[idx];
  if (!e) return;
  openModal("📝 Нова нотатка", `
    <p class="muted" style="margin-top:0">${esc(e.subject || "Пара")} · ${esc(state.dayData.display_date)}</p>
    <div class="field">
      <label>Текст нотатки / дедлайну</label>
      <textarea id="note-text-inp" class="textarea" placeholder="Напр.: підготувати реферат або принести ноти..."></textarea>
    </div>
    <button class="btn btn-full" onclick="saveNewNote(${idx})">Зберегти</button>
  `);
}

async function saveNewNote(idx) {
  const e = state.dayData.entries[idx];
  const text = document.getElementById("note-text-inp").value.trim();
  if (!text) return toast("Введи текст нотатки");
  try {
    await api("/api/notes", {
      method: "POST",
      json: { lesson_key: e.note_key, lesson_label: `${e.subject || "Пара"} (${state.dayData.display_date})`, text },
    });
    closeModal();
    haptic("medium");
    toast("Нотатку додано");
    await renderScheduleTab();
  } catch (err) { toast(err.message); }
}

function openEditNoteModal(id, text) {
  openModal("✏️ Редагувати нотатку", `
    <div class="field">
      <textarea id="note-edit-inp" class="textarea">${esc(text)}</textarea>
    </div>
    <button class="btn btn-full" onclick="submitEditNote(${id})">Оновити</button>
  `);
}

async function submitEditNote(id) {
  const text = document.getElementById("note-edit-inp").value.trim();
  if (!text) return toast("Текст не може бути порожнім");
  try {
    await api(`/api/notes/${id}`, { method: "PUT", json: { text } });
    closeModal();
    toast("Нотатку оновлено");
    await renderScheduleTab();
  } catch (err) { toast(err.message); }
}

async function deleteNote(id) {
  try {
    await api(`/api/notes/${id}`, { method: "DELETE" });
    toast("Нотатку видалено");
    if (state.tab === "schedule") await renderScheduleTab();
  } catch (err) { toast(err.message); }
}

async function openAllNotesModal() {
  openModal("📝 Усі мої нотатки", `<div class="loader-wrap"><div class="spinner"></div></div>`);
  try {
    const { notes } = await api("/api/notes");
    if (!notes.length) {
      document.getElementById("modal-body").innerHTML = `<div class="empty-state">У тебе ще немає нотаток.</div>`;
      return;
    }
    const items = notes.map(n => `
      <div class="card" style="margin-bottom:8px">
        <div class="small muted">${esc(n.lesson_label)}</div>
        <div style="margin:4px 0 8px">${esc(n.text)}</div>
        <button class="btn btn-danger btn-sm" onclick="deleteNoteFromAll(${n.id})">🗑 Видалити</button>
      </div>`).join("");
    document.getElementById("modal-body").innerHTML = `
      ${items}
      <button class="btn btn-danger btn-full" onclick="deleteAllNotes()">🗑 Видалити всі нотатки</button>`;
  } catch (e) { toast(e.message); }
}

async function deleteNoteFromAll(id) {
  await api(`/api/notes/${id}`, { method: "DELETE" });
  toast("Видалено");
  await openAllNotesModal();
  if (state.tab === "schedule") renderScheduleTab();
}

async function deleteAllNotes() {
  if (!confirm("Видалити всі нотатки?")) return;
  await api("/api/notes", { method: "DELETE" });
  closeModal();
  toast("Усі нотатки видалено");
  if (state.tab === "schedule") renderScheduleTab();
}

async function openCalendarModal(year, month) {
  const [sy, sm] = state.selectedDate.split("-").map(Number);
  const y = year || sy;
  const m = month || sm;
  openModal(`📆 ${MONTH_UA[m]} ${y}`, `<div class="loader-wrap"><div class="spinner"></div></div>`);
  try {
    const data = await apiCached(`/api/calendar?year=${y}&month=${m}`, { ttl: 600000, staleAfter: 120000 });
    const firstDow = (new Date(Date.UTC(y, m - 1, 1)).getUTCDay() + 6) % 7;
    const daysInMonth = new Date(Date.UTC(y, m, 0)).getUTCDate();
    let cells = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Нд"].map(d => `<div class="cal-dow">${d}</div>`).join("");
    for (let i = 0; i < firstDow; i++) cells += `<div class="cal-cell empty"></div>`;
    for (let day = 1; day <= daysInMonth; day++) {
      const iso = `${y}-${String(m).padStart(2, "0")}-${String(day).padStart(2, "0")}`;
      const info = data.days[iso] || {};
      const cls = ["cal-cell"];
      if (iso === state.boot.today) cls.push("today");
      if (iso === state.selectedDate) cls.push("selected");
      const dots = (info.count ? `<span class="cal-dot"></span>` : "") + (info.has_session ? `<span class="cal-dot ses"></span>` : "");
      cells += `<button class="${cls.join(" ")}" onclick="pickCalendarDate('${iso}')">${day}<span class="cal-dots">${dots}</span></button>`;
    }
    const prevY = m === 1 ? y - 1 : y, prevM = m === 1 ? 12 : m - 1;
    const nextY = m === 12 ? y + 1 : y, nextM = m === 12 ? 1 : m + 1;
    document.getElementById("modal-body").innerHTML = `
      <div class="btn-row" style="margin-bottom:10px">
        <button class="btn btn-sec btn-sm" onclick="openCalendarModal(${prevY},${prevM})">◀ Попередній</button>
        <button class="btn btn-sec btn-sm" onclick="openCalendarModal(${nextY},${nextM})">Наступний ▶</button>
      </div>
      <div class="cal-grid">${cells}</div>`;
  } catch (e) { toast(e.message); }
}

async function pickCalendarDate(iso) {
  state.selectedDate = iso;
  closeModal();
  await renderScheduleTab();
}

function openSearchModal() {
  openModal("🔍 Пошук по розкладу (14 днів)", `
    <div class="field">
      <input id="search-inp" class="input" placeholder="Предмет, викладач або аудиторія..." oninput="runSearch(this.value)" />
    </div>
    <div id="search-res" class="muted">Введи щонайменше 2 символи...</div>
  `);
}

let _searchTimer = null;
function runSearch(val) {
  clearTimeout(_searchTimer);
  _searchTimer = setTimeout(async () => {
    const box = document.getElementById("search-res");
    if (!box) return;
    if (val.trim().length < 2) { box.innerHTML = "Введи щонайменше 2 символи..."; return; }
    try {
      const { results } = await api(`/api/search?q=${encodeURIComponent(val.trim())}`);
      if (!results.length) { box.innerHTML = `<div class="empty-state">Нічого не знайдено</div>`; return; }
      box.innerHTML = results.map(r => `
        <div class="card" style="cursor:pointer" onclick="pickCalendarDate('${r.date}')">
          <div class="small muted">${esc(r.day_name)}, ${esc(r.display_date)} · ${esc(r.entry.time || "")}</div>
          <div style="font-weight:700">${esc(r.entry.subject || "")}</div>
          <div class="small muted">${esc(r.entry.teacher || "")} ${r.entry.room ? "· " + esc(r.entry.room) : ""}</div>
        </div>`).join("");
    } catch (e) { box.innerHTML = esc(e.message); }
  }, 260);
}

// ================================================================== НАВЧАННЯ

async function renderStudyTab() {
  const subs = [
    ["session", "🧾 Сесія"],
    ["upcoming", "🗓 Найближчі"],
    ["individual", "🎓 Індивідуальні"],
    ["materials", "📚 Матеріали"],
  ];
  if (hasPerm("schedule")) subs.push(["edit", "✏️ Редагувати"]);

  const chipsHtml = `<div class="chips">${subs.map(([id, lbl]) =>
    `<button class="chip ${state.studySub === id ? "active" : ""}" onclick="setStudySub('${id}')">${lbl}</button>`
  ).join("")}</div><div id="study-body"><div class="loader-wrap"><div class="spinner"></div></div></div>`;

  document.getElementById("view-root").innerHTML = chipsHtml;
  const body = document.getElementById("study-body");

  if (state.studySub === "session") await renderSessionSub(body);
  else if (state.studySub === "upcoming") await renderUpcomingSub(body);
  else if (state.studySub === "individual") await renderIndividualSub(body);
  else if (state.studySub === "materials") await renderMaterialsSub(body);
  else if (state.studySub === "edit") await renderEditScheduleSub(body);
}

async function setStudySub(sub) {
  haptic("light");
  state.studySub = sub;
  await renderStudyTab();
}

async function renderSessionSub(el) {
  const { days } = await apiCached("/api/session", { ttl: 600000, staleAfter: 120000, onFresh: () => { if (state.tab === "study" && state.studySub === "session") renderStudyTab(); } });
  if (!days.length) {
    el.innerHTML = `<div class="card empty-state"><div class="big-ico">🧾</div><div>Розклад сесії поки не додано</div></div>`;
    return;
  }
  el.innerHTML = days.map(d => `
    <div class="section-heading">${esc(d.day_name)}, ${esc(d.display_date)}</div>
    ${d.entries.map(e => `
      <div class="lesson-card session">
        <div class="lesson-meta"><b>${esc(e.kind || "Сесія")}</b> · 🕐 ${esc(e.time || "—")}</div>
        <div class="lesson-subject">${esc(e.subject || "")}</div>
        ${e.teacher ? `<div class="lesson-detail">👤 ${esc(e.teacher)}</div>` : ""}
        ${e.room ? `<div class="lesson-detail">📍 ${esc(e.room)}</div>` : ""}
        ${e.zoom ? `<div class="lesson-actions"><button class="btn btn-sm" onclick="openExternal('${esc(e.zoom.link)}')">🎥 Zoom ↗</button></div>` : ""}
      </div>`).join("")}
  `).join("");
}

async function renderUpcomingSub(el) {
  const data = await apiCached(`/api/upcoming?week=${state.upcomingWeek}`, { ttl: 300000, staleAfter: 60000 });
  const nav = `
    <div class="day-nav">
      <button class="btn btn-sec btn-sm" ${data.week_offset <= 0 ? "disabled" : ""} onclick="shiftUpcoming(-1)">◀</button>
      <div class="day-nav-center">
        <div class="day-nav-date">Тиждень ${esc(data.range_label)}</div>
        <div class="day-nav-sub">Семінари, практичні та ПК</div>
      </div>
      <button class="btn btn-sec btn-sm" ${data.week_offset >= data.max_weeks ? "disabled" : ""} onclick="shiftUpcoming(1)">▶</button>
    </div>`;
  if (!data.items.length) {
    el.innerHTML = nav + `<div class="card empty-state"><div class="big-ico">✨</div><div>На цьому тижні важливих занять немає</div></div>`;
    return;
  }
  el.innerHTML = nav + data.items.map(it => `
    <div class="lesson-card">
      <div class="lesson-meta"><b>${esc(it.day_name)}, ${esc(it.display_date)}</b> · 🕐 ${esc(it.time || "")}</div>
      <div class="lesson-subject">${esc(it.subject || "")}</div>
      <div class="lesson-detail">${esc(it.type_line || "")}</div>
      ${it.teacher ? `<div class="lesson-detail">👤 ${esc(it.teacher)}</div>` : ""}
    </div>`).join("");
}

async function shiftUpcoming(delta) {
  state.upcomingWeek = Math.max(0, state.upcomingWeek + delta);
  await renderStudyTab();
}

async function renderIndividualSub(el) {
  const { lessons, has_import } = await apiCached("/api/individual", { onFresh: () => { if (state.tab === "study" && state.studySub === "individual") renderStudyTab(); } });
  let html = `
    <div class="btn-row" style="margin-bottom:10px">
      <button class="btn btn-sm" onclick="openAddIndModal()">➕ Додати вручну</button>
      ${!has_import ? `<button class="btn btn-sec btn-sm" onclick="openImportIndModal()">📥 Імпорт з Excel</button>` : ""}
    </div>`;
  if (!lessons.length) {
    html += `<div class="card empty-state"><div class="big-ico">🎓</div><div>Індивідуальних занять ще немає</div></div>`;
  } else {
    html += lessons.map(l => `
      <div class="lesson-card individual">
        <div class="lesson-meta">
          <span>${esc(l.weekday || l.date || "")} · 🕐 ${esc(l.time || "")}</span>
          <span class="badge">${l.source === "import" ? "Excel" : "Вручну"}</span>
        </div>
        <div class="lesson-subject">${esc(l.subject)}</div>
        ${l.teacher ? `<div class="lesson-detail">👤 ${esc(l.teacher)}</div>` : ""}
        ${l.room ? `<div class="lesson-detail">📍 ${esc(l.room)}</div>` : ""}
        <div class="lesson-actions">
          <button class="btn btn-danger btn-sm" onclick="deleteInd(${l.id})">🗑 Видалити</button>
        </div>
      </div>`).join("");
    html += `<button class="btn btn-danger btn-full" onclick="deleteAllInd()">🗑 Видалити всі індивідуальні</button>`;
  }
  el.innerHTML = html;
}

function openAddIndModal() {
  openModal("➕ Індивідуальне заняття", `
    <div class="field"><label>Предмет *</label><input id="ind-subj" class="input" placeholder="Напр. Вокал / Фортепіано" /></div>
    <div class="field"><label>День тижня або дата ДД.ММ *</label><input id="ind-when" class="input" placeholder="Понеділок або 15.09" /></div>
    <div class="field"><label>Час *</label><input id="ind-time" class="input" placeholder="16:00 - 16:45" /></div>
    <div class="field"><label>Викладач</label><input id="ind-teacher" class="input" /></div>
    <div class="field"><label>Аудиторія / посилання</label><input id="ind-room" class="input" /></div>
    <button class="btn btn-full" onclick="submitIndAdd()">Зберегти</button>
  `);
}

async function submitIndAdd() {
  try {
    await api("/api/individual", {
      method: "POST",
      json: {
        subject: document.getElementById("ind-subj").value,
        when: document.getElementById("ind-when").value,
        time: document.getElementById("ind-time").value,
        teacher: document.getElementById("ind-teacher").value,
        room: document.getElementById("ind-room").value,
      },
    });
    closeModal();
    toast("Заняття додано");
    await renderStudyTab();
  } catch (e) { toast(e.message); }
}

async function deleteInd(id) {
  await api(`/api/individual/${id}`, { method: "DELETE" });
  toast("Видалено");
  await renderStudyTab();
}

async function deleteAllInd() {
  if (!confirm("Видалити всі індивідуальні заняття?")) return;
  await api("/api/individual", { method: "DELETE" });
  toast("Усі індивідуальні видалено");
  await renderStudyTab();
}

function openImportIndModal() {
  state.importPreview = null;
  openModal("📥 Імпорт індивідуальних з Excel", `
    <div class="field"><label>Файл .xlsx</label><input id="ind-xlsx" type="file" accept=".xlsx" class="input" /></div>
    <div class="field"><label>Твоє прізвище</label><input id="ind-surname" class="input" placeholder="Напр. Лузан" /></div>
    <button class="btn btn-full" onclick="previewIndImport()">Знайти мої заняття</button>
    <div id="ind-preview-box" style="margin-top:12px"></div>
  `);
}

async function previewIndImport() {
  const file = document.getElementById("ind-xlsx").files[0];
  const surname = document.getElementById("ind-surname").value.trim();
  if (!file || !surname) return toast("Обери файл і введи прізвище");
  const fd = new FormData();
  fd.append("file", file);
  fd.append("surname", surname);
  try {
    const { lessons } = await api("/api/individual/import/preview", { method: "POST", body: fd });
    state.importPreview = lessons;
    const box = document.getElementById("ind-preview-box");
    if (!lessons.length) {
      box.innerHTML = `<div class="muted">За прізвищем «${esc(surname)}» нічого не знайдено.</div>`;
      return;
    }
    box.innerHTML = `
      <div class="small muted" style="margin-bottom:6px">Знайдено занять: ${lessons.length}</div>
      ${lessons.map(l => `<div class="card" style="padding:8px 10px"><b>${esc(l.subject)}</b> · ${esc(l.weekday || l.date || "")} ${esc(l.time || "")}</div>`).join("")}
      <button class="btn btn-full" onclick="confirmIndImport()">✅ Зберегти ці заняття</button>`;
  } catch (e) { toast(e.message); }
}

async function confirmIndImport() {
  try {
    const { saved } = await api("/api/individual/import/confirm", { method: "POST", json: { lessons: state.importPreview } });
    closeModal();
    toast(`Імпортовано ${saved} занять`);
    await renderStudyTab();
  } catch (e) { toast(e.message); }
}

async function renderMaterialsSub(el, subjectFilter = "", searchQ = "") {
  const params = new URLSearchParams();
  if (subjectFilter) params.set("subject", subjectFilter);
  if (searchQ) params.set("q", searchQ);
  const qs = params.toString() ? `?${params.toString()}` : "";
  const { subjects, materials, schedule_subjects } = await apiCached(`/api/materials${qs}`, { onFresh: () => { if (state.tab === "study" && state.studySub === "materials" && !searchQ) renderStudyTab(); } });
  window._schedSubjects = schedule_subjects;

  let html = `
    <div class="btn-row" style="margin-bottom:10px">
      <input id="mat-search-inp" class="input" style="flex:2" placeholder="🔍 Пошук матеріалів..." value="${esc(searchQ)}"
        onkeydown="if(event.key==='Enter') renderMaterialsSub(document.getElementById('study-body'), '', this.value.trim())" />
      <button class="btn btn-sec btn-sm" style="flex:0 0 auto" onclick="renderMaterialsSub(document.getElementById('study-body'), '', document.getElementById('mat-search-inp').value.trim())">Знайти</button>
    </div>`;
  if (hasPerm("materials")) {
    html += `<button class="btn btn-full" style="margin-bottom:10px" onclick="openAddMaterialModal()">➕ Додати матеріал</button>`;
  }
  if (subjects.length) {
    html += `<div class="chips">
      <button class="chip ${!subjectFilter ? "active" : ""}" onclick="renderMaterialsSub(document.getElementById('study-body'), '')">Усі</button>
      ${subjects.map(s => `<button class="chip ${subjectFilter === s ? "active" : ""}" onclick="renderMaterialsSub(document.getElementById('study-body'), '${esc(s).replace(/'/g, "\\'")}')">${esc(s)}</button>`).join("")}
    </div>`;
  }
  if (!materials.length) {
    html += `<div class="card empty-state"><div class="big-ico">📚</div><div>Матеріалів поки немає</div></div>`;
  } else {
    html += materials.map(m => `
      <div class="card">
        <div class="small muted">${esc(m.subject)}</div>
        <div class="card-title">${esc(m.title)}</div>
        <div class="btn-row">
          ${m.url ? `<button class="btn btn-sm" onclick="openExternal('${esc(m.url)}')">🔗 Відкрити</button>` : ""}
          ${m.file_id ? `<button class="btn btn-sm" onclick="sendMaterialToChat(${m.id})">📩 Надіслати файл у чат</button>` : ""}
          ${hasPerm("materials") ? `<button class="btn btn-danger btn-sm" onclick="deleteMaterial(${m.id})">🗑</button>` : ""}
        </div>
      </div>`).join("");
  }
  el.innerHTML = html;
}

async function sendMaterialToChat(id) {
  try {
    await api(`/api/materials/${id}/send`, { method: "POST" });
    toast("Файл надіслано в чат із ботом 📩");
  } catch (e) { toast(e.message); }
}

function openAddMaterialModal() {
  const opts = (window._schedSubjects || []).map(s => `<option value="${esc(s)}"></option>`).join("");
  openModal("➕ Новий матеріал", `
    <div class="field"><label>Предмет *</label><input id="mat-subj" class="input" list="subj-list" /><datalist id="subj-list">${opts}</datalist></div>
    <div class="field"><label>Назва *</label><input id="mat-title" class="input" /></div>
    <div class="field"><label>Посилання (URL)</label><input id="mat-url" class="input" placeholder="https://..." /></div>
    <div class="field"><label>Або файл (PDF, DOCX, фото...)</label><input id="mat-file" type="file" class="input" /></div>
    <button class="btn btn-full" onclick="submitMaterial()">Зберегти</button>
  `);
}

async function submitMaterial() {
  const subject = document.getElementById("mat-subj").value.trim();
  const title = document.getElementById("mat-title").value.trim();
  const url = document.getElementById("mat-url").value.trim();
  const file = document.getElementById("mat-file").files[0];
  try {
    if (file) {
      const fd = new FormData();
      fd.append("subject", subject);
      fd.append("title", title);
      fd.append("url", url);
      fd.append("file", file);
      await api("/api/materials", { method: "POST", body: fd });
    } else {
      await api("/api/materials", { method: "POST", json: { subject, title, url } });
    }
    closeModal();
    toast("Матеріал додано");
    await renderStudyTab();
  } catch (e) { toast(e.message); }
}

async function deleteMaterial(id) {
  await api(`/api/materials/${id}`, { method: "DELETE" });
  toast("Матеріал видалено");
  await renderStudyTab();
}

async function renderEditScheduleSub(el) {
  const iso = state.selectedDate;
  const { entries } = await api(`/api/edit/day?date=${encodeURIComponent(iso)}`);
  let html = `
    <div class="card">
      <div class="field" style="margin-bottom:8px">
        <label>Дата редагування розкладу групи</label>
        <input type="date" class="input" value="${iso}" onchange="state.selectedDate=this.value; renderStudyTab()" />
      </div>
      <button class="btn btn-full btn-sm" onclick="openAddOverrideModal('${iso}')">➕ Додати позачергову пару</button>
    </div>`;

  html += entries.map((e, idx) => `
    <div class="lesson-card ${e.cancelled ? "cancelled" : (e.changed ? "changed" : "")}">
      <div class="lesson-meta">Пара ${esc(e.pair)} · ${esc(e.time || "")}</div>
      <div class="lesson-subject">${esc(e.subject || "")}</div>
      <div class="lesson-actions">
        ${(e.cancelled || e.changed || e.source === "override_add")
          ? `<button class="btn btn-sec btn-sm" onclick="revertOverride(${e.override_id})">↩️ Повернути базову</button>`
          : `<button class="btn btn-danger btn-sm" onclick="cancelOverride('${iso}', ${idx})">⛔ Скасувати</button>
             <button class="btn btn-sec btn-sm" onclick="openChangeOverrideModal('${iso}', ${idx}, '${esc(e.subject || "").replace(/'/g, "\\'")}', '${esc(e.time || "").replace(/'/g, "\\'")}', '${esc(e.teacher || "").replace(/'/g, "\\'")}', '${esc(e.room || "").replace(/'/g, "\\'")}')">✏️ Змінити</button>`}
      </div>
    </div>`).join("");
  el.innerHTML = html;
}

async function cancelOverride(iso, idx) {
  if (!confirm("Скасувати цю пару для всієї групи?")) return;
  await api("/api/edit/cancel", { method: "POST", json: { date: iso, idx } });
  toast("Пару скасовано, групу повідомлено");
  await renderStudyTab();
}

async function revertOverride(override_id) {
  await api("/api/edit/revert", { method: "POST", json: { override_id } });
  toast("Повернуто базовий розклад");
  await renderStudyTab();
}

function openChangeOverrideModal(iso, idx, subj, time, teacher, room) {
  openModal("✏️ Змінити пару", `
    <div class="field"><label>Предмет</label><input id="ov-subj" class="input" value="${esc(subj)}" /></div>
    <div class="field"><label>Час</label><input id="ov-time" class="input" value="${esc(time)}" /></div>
    <div class="field"><label>Викладач</label><input id="ov-teacher" class="input" value="${esc(teacher)}" /></div>
    <div class="field"><label>Аудиторія</label><input id="ov-room" class="input" value="${esc(room)}" /></div>
    <div class="field"><label>Примітка</label><input id="ov-note" class="input" /></div>
    <button class="btn btn-full" onclick="submitChangeOverride('${iso}', ${idx})">Зберегти і повідомити групу</button>
  `);
}

async function submitChangeOverride(iso, idx) {
  await api("/api/edit/change", {
    method: "POST",
    json: {
      date: iso, idx,
      subject: document.getElementById("ov-subj").value,
      time: document.getElementById("ov-time").value,
      teacher: document.getElementById("ov-teacher").value,
      room: document.getElementById("ov-room").value,
      note: document.getElementById("ov-note").value,
    },
  });
  closeModal();
  toast("Зміну збережено");
  await renderStudyTab();
}

function openAddOverrideModal(iso) {
  openModal("➕ Позачергова пара", `
    <div class="field"><label>Предмет *</label><input id="ova-subj" class="input" /></div>
    <div class="field"><label>Час *</label><input id="ova-time" class="input" placeholder="14:10 - 15:30" /></div>
    <div class="field"><label>Викладач</label><input id="ova-teacher" class="input" /></div>
    <div class="field"><label>Аудиторія</label><input id="ova-room" class="input" /></div>
    <button class="btn btn-full" onclick="submitAddOverride('${iso}')">Додати</button>
  `);
}

async function submitAddOverride(iso) {
  try {
    await api("/api/edit/add", {
      method: "POST",
      json: {
        date: iso,
        subject: document.getElementById("ova-subj").value,
        time: document.getElementById("ova-time").value,
        teacher: document.getElementById("ova-teacher").value,
        room: document.getElementById("ova-room").value,
      },
    });
    closeModal();
    toast("Пару додано");
    await renderStudyTab();
  } catch (e) { toast(e.message); }
}

// ================================================================== ПРАКТИКА

async function renderPracticeTab() {
  const subs = [
    ["diary", "📓 Щоденник"],
    ["docs", "📄 Документи"],
    ["news", "📢 Новини"],
    ["rem", "🔔 Нагадування"],
  ];
  document.getElementById("view-root").innerHTML = `
    ${!state.boot.profile_complete ? `
      <div class="card" style="border-left:4px solid var(--warn)">
        <div class="card-title">⚠️ Заповни профіль практики</div>
        <p class="muted" style="margin:0 0 8px">Для щоденника та .docx-звіту потрібні ПІБ і родовий відмінок.</p>
        <button class="btn btn-sm" onclick="switchTab('profile')">Перейти до профілю</button>
      </div>` : ""}
    <div class="chips">${subs.map(([id, lbl]) =>
      `<button class="chip ${state.practiceSub === id ? "active" : ""}" onclick="setPracticeSub('${id}')">${lbl}</button>`
    ).join("")}</div>
    <div id="practice-body"><div class="loader-wrap"><div class="spinner"></div></div></div>`;

  const body = document.getElementById("practice-body");
  if (state.practiceSub === "diary") await renderPracticeDiary(body);
  else if (state.practiceSub === "docs") renderPracticeDocs(body);
  else if (state.practiceSub === "news") await renderPracticeNews(body);
  else if (state.practiceSub === "rem") renderPracticeReminders(body);
}

async function setPracticeSub(sub) {
  haptic("light");
  state.practiceSub = sub;
  await renderPracticeTab();
}

async function renderPracticeDiary(el) {
  const { entries } = await apiCached("/api/practice/entries", { onFresh: () => { if (state.tab === "practice" && state.practiceSub === "diary") renderPracticeTab(); } });
  let html = `
    <div class="btn-row" style="margin-bottom:10px">
      <button class="btn" onclick="openAiEntryModal()">✨ Додати запис (ШІ)</button>
      <button class="btn btn-sec" onclick="openManualEntryModal()">✍️ Вручну</button>
    </div>`;

  if (!entries.length) {
    html += `<div class="card empty-state"><div class="big-ico">📓</div><div>У щоденнику ще немає записів</div></div>`;
  } else {
    html += entries.slice().reverse().map(e => `
      <div class="card">
        <div class="card-title">
          <span>📅 ${esc(e.entry_date)}</span>
          <span class="badge">${(e.photos || []).length} фото</span>
        </div>
        <div style="white-space:pre-wrap;margin-bottom:6px">${esc(e.tasks)}</div>
        ${e.annotation ? `<div class="muted" style="white-space:pre-wrap;margin-bottom:8px"><i>${esc(e.annotation)}</i></div>` : ""}
        ${(e.photos || []).map(p => `
          <div class="note-pill">
            <span>📷 ${esc(p.caption || "Фото")}</span>
            <span style="white-space:nowrap">
              <button class="icon-btn" style="width:26px;height:26px;font-size:12px" onclick="editPracticePhotoCaption(${p.id}, '${esc(p.caption || "").replace(/'/g, "\'")}')">✏️</button>
              <button class="icon-btn" style="width:26px;height:26px;font-size:12px" onclick="deletePracticePhoto(${p.id})">🗑</button>
            </span>
          </div>`).join("")}
        <div class="lesson-actions">
          <button class="btn btn-sec btn-sm" onclick="openUploadPhotoModal(${e.id})">📷 Додати фото</button>
          <button class="btn btn-sec btn-sm" onclick="openEditEntryModal(${e.id}, '${esc(e.entry_date)}', \`${esc(e.tasks)}\`, \`${esc(e.annotation || "")}\`)">✏️ Редагувати</button>
          <button class="btn btn-danger btn-sm" onclick="deletePracticeEntry(${e.id})">🗑</button>
        </div>
      </div>`).join("");
  }
  el.innerHTML = html;
}

function openAiEntryModal() {
  state.aiWizard = { step: 0, date: state.boot.today, raw: "", questions: [], answers: "", draft: null };
  openModal("✨ Новий запис щоденника з ШІ", `
    <div class="field"><label>Дата</label><input id="ai-date" type="date" class="input" value="${state.boot.today}" /></div>
    <div class="field"><label>Опиши своїми словами, що робив(ла)</label>
      <textarea id="ai-raw" class="textarea" placeholder="Напр.: провів репетицію хору, розбирали 2-гу партію народної пісні, виставляв світло..."></textarea>
    </div>
    <button id="ai-step1-btn" class="btn btn-full" onclick="aiAnalyzeStep()">Далі →</button>
    <div id="ai-wizard-area" style="margin-top:12px"></div>
  `);
}

async function aiAnalyzeStep() {
  const entry_date = document.getElementById("ai-date").value;
  const raw = document.getElementById("ai-raw").value.trim();
  if (!raw) return toast("Опиши свою роботу");
  state.aiWizard.date = entry_date;
  state.aiWizard.raw = raw;
  const area = document.getElementById("ai-wizard-area");
  area.innerHTML = `<div class="loader-wrap"><div class="spinner"></div><p class="muted">ШІ аналізує опис...</p></div>`;
  try {
    const { analysis } = await api("/api/practice/ai/analyze", { method: "POST", json: { entry_date, raw } });
    const qs = analysis?.questions || [];
    if (qs.length) {
      area.innerHTML = `
        <div class="card" style="background:var(--bg-sec)">
          <div class="small" style="font-weight:700;margin-bottom:6px">Навідні питання ШІ (можна пропустити):</div>
          <ul style="margin:0 0 8px;padding-left:18px;font-size:13px">${qs.map(q => `<li>${esc(q)}</li>`).join("")}</ul>
          <textarea id="ai-answers" class="textarea" placeholder="Твої відповіді (необов'язково)..."></textarea>
        </div>
        <button class="btn btn-full" onclick="aiGenerateStep()">✨ Згенерувати запис</button>`;
    } else {
      await aiGenerateStep();
    }
  } catch (e) {
    area.innerHTML = `<p class="muted">⚠️ ${esc(e.message)}</p>`;
  }
}

async function aiGenerateStep() {
  const answers = document.getElementById("ai-answers")?.value?.trim() || "";
  const extra = document.getElementById("ai-extra")?.value?.trim() || "";
  state.aiWizard.answers = answers;
  const area = document.getElementById("ai-wizard-area");
  area.innerHTML = `<div class="loader-wrap"><div class="spinner"></div><p class="muted">Генерую академічний запис...</p></div>`;
  try {
    const { draft } = await api("/api/practice/ai/generate", {
      method: "POST",
      json: { entry_date: state.aiWizard.date, raw: state.aiWizard.raw, answers, extra },
    });
    state.aiWizard.draft = draft;
    area.innerHTML = `
      <div class="field"><label>Зміст виконаних робіт (можна підправити)</label>
        <textarea id="ai-draft-tasks" class="textarea">${esc(draft.tasks || "")}</textarea>
      </div>
      <div class="field"><label>Анотація / рефлексія</label>
        <textarea id="ai-draft-ann" class="textarea">${esc(draft.annotation || "")}</textarea>
      </div>
      <div class="field"><label>Побажання для перегенерації (необов'язково)</label>
        <input id="ai-extra" class="input" placeholder="Напр.: зроби коротше / додай назву твору..." />
      </div>
      <div class="btn-row">
        <button class="btn btn-sec" onclick="aiGenerateStep()">🔄 Перегенерувати</button>
        <button class="btn" onclick="saveAiDraft()">✅ Зберегти</button>
      </div>`;
  } catch (e) {
    area.innerHTML = `<p class="muted">⚠️ ${esc(e.message)}</p>`;
  }
}

async function saveAiDraft() {
  try {
    await api("/api/practice/entries", {
      method: "POST",
      json: {
        entry_date: state.aiWizard.date,
        tasks: document.getElementById("ai-draft-tasks").value,
        annotation: document.getElementById("ai-draft-ann").value,
      },
    });
    closeModal();
    haptic("medium");
    toast("Запис збережено у щоденник ✅");
    await renderPracticeTab();
  } catch (e) { toast(e.message); }
}

function openManualEntryModal() {
  openModal("✍️ Запис у щоденник вручну", `
    <div class="field"><label>Дата</label><input id="me-date" type="date" class="input" value="${state.boot.today}" /></div>
    <div class="field"><label>Виконані роботи *</label><textarea id="me-tasks" class="textarea"></textarea></div>
    <div class="field"><label>Анотація</label><textarea id="me-ann" class="textarea"></textarea></div>
    <button class="btn btn-full" onclick="saveManualEntry()">Зберегти</button>
  `);
}

async function saveManualEntry() {
  try {
    await api("/api/practice/entries", {
      method: "POST",
      json: {
        entry_date: document.getElementById("me-date").value,
        tasks: document.getElementById("me-tasks").value,
        annotation: document.getElementById("me-ann").value,
      },
    });
    closeModal();
    toast("Запис збережено");
    await renderPracticeTab();
  } catch (e) { toast(e.message); }
}

function openEditEntryModal(id, entry_date, tasks, annotation) {
  openModal("✏️ Редагувати запис", `
    <div class="field"><label>Дата</label><input id="ee-date" type="date" class="input" value="${esc(entry_date)}" /></div>
    <div class="field"><label>Виконані роботи</label><textarea id="ee-tasks" class="textarea">${esc(tasks)}</textarea></div>
    <div class="field"><label>Анотація</label><textarea id="ee-ann" class="textarea">${esc(annotation)}</textarea></div>
    <button class="btn btn-full" onclick="submitEditEntry(${id})">Оновити</button>
  `);
}

async function submitEditEntry(id) {
  await api(`/api/practice/entries/${id}`, {
    method: "PUT",
    json: {
      entry_date: document.getElementById("ee-date").value,
      tasks: document.getElementById("ee-tasks").value,
      annotation: document.getElementById("ee-ann").value,
    },
  });
  closeModal();
  toast("Запис оновлено");
  await renderPracticeTab();
}

async function deletePracticeEntry(id) {
  if (!confirm("Видалити запис і його фото?")) return;
  await api(`/api/practice/entries/${id}`, { method: "DELETE" });
  toast("Запис видалено");
  await renderPracticeTab();
}

function openUploadPhotoModal(entryId) {
  openModal("📷 Додати фото-додатки", `
    <div class="field"><label>Фото (можна обрати одразу кілька)</label><input id="ph-file" type="file" accept="image/*" multiple class="input" onchange="onPhotosPicked()" /></div>
    <div id="ph-list" class="small muted"></div>
    <div class="field" id="ph-cap-wrap"><label>Підпис (необов'язково)</label><input id="ph-cap" class="input" placeholder="Автопідпис, якщо порожньо" /></div>
    <div class="small muted" id="ph-hint" style="display:none;margin-bottom:8px">Для кількох фото підписи створюються автоматично — потім кожен можна змінити олівцем ✏️ біля фото.</div>
    <button id="ph-upload-btn" class="btn btn-full" onclick="submitUploadPhoto(${entryId}, this)">Завантажити</button>
  `);
}

function onPhotosPicked() {
  const files = Array.from(document.getElementById("ph-file").files || []);
  const many = files.length > 1;
  document.getElementById("ph-cap-wrap").style.display = many ? "none" : "";
  document.getElementById("ph-hint").style.display = many ? "" : "none";
  document.getElementById("ph-list").textContent = files.length
    ? `Обрано: ${files.length} ${files.length === 1 ? "фото" : "фото"} · ${(files.reduce((n, f) => n + f.size, 0) / 1048576).toFixed(1)} МБ`
    : "";
}

async function compressPhotoIfNeeded(file, maxSide = 1600, quality = 0.85) {
  if (!file.type.startsWith("image/") || file.size < 900 * 1024) return file;
  try {
    const bmp = await createImageBitmap(file);
    const scale = Math.min(1, maxSide / Math.max(bmp.width, bmp.height));
    const w = Math.round(bmp.width * scale);
    const h = Math.round(bmp.height * scale);
    const canvas = document.createElement("canvas");
    canvas.width = w;
    canvas.height = h;
    canvas.getContext("2d").drawImage(bmp, 0, 0, w, h);
    bmp.close?.();
    const blob = await new Promise(res => canvas.toBlob(res, "image/jpeg", quality));
    if (blob && blob.size < file.size) {
      return new File([blob], (file.name || "photo").replace(/\.[^.]+$/, "") + ".jpg", { type: "image/jpeg" });
    }
  } catch (_) {}
  return file;
}

const PHOTOS_PER_BATCH = 5;  // менші пачки: менший запит, видно прогрес, збій не губить усе

async function submitUploadPhoto(entryId, btn) {
  const files = Array.from(document.getElementById("ph-file").files || []);
  if (!files.length) return toast("Обери фото");
  const single = files.length === 1;
  const caption = single ? document.getElementById("ph-cap").value.trim() : "";
  if (btn) btn.disabled = true;
  let done = 0;
  try {
    for (let i = 0; i < files.length; i += PHOTOS_PER_BATCH) {
      const batch = files.slice(i, i + PHOTOS_PER_BATCH);
      if (btn) btn.textContent = `⏳ Завантажую ${Math.min(i + batch.length, files.length)}/${files.length}…`;
      const fd = new FormData();
      for (const raw of batch) {
        fd.append("photo", await compressPhotoIfNeeded(raw));
        fd.append("caption", caption);  // порожній → автопідпис на сервері
      }
      await api(`/api/practice/entries/${entryId}/photos`, { method: "POST", body: fd });
      done += batch.length;
    }
    closeModal();
    haptic("medium");
    toast(done === 1 ? "Фото додано ✅" : `Додано фото: ${done} ✅`);
    await renderPracticeTab();
  } catch (e) {
    // Частину пачок могло вже зберегтися — не даємо повторити їх і створити дублі.
    if (done) {
      closeModal();
      toast(`Додано ${done} з ${files.length}. Помилка: ${e.message}`);
      await renderPracticeTab();
      return;
    }
    toast(e.message);
    if (btn) { btn.disabled = false; btn.textContent = "Завантажити"; }
  }
}

async function deletePracticePhoto(photoId) {
  await api(`/api/practice/photos/${photoId}`, { method: "DELETE" });
  toast("Фото видалено");
  await renderPracticeTab();
}

function editPracticePhotoCaption(photoId, curCaption) {
  openModal("✏️ Підпис фото", `
    <div class="field"><input id="ph-edit-cap" class="input" value="${esc(curCaption)}" /></div>
    <button class="btn btn-full" onclick="submitEditPhotoCaption(${photoId})">Зберегти</button>
  `);
}

async function submitEditPhotoCaption(photoId) {
  const caption = document.getElementById("ph-edit-cap").value.trim();
  if (!caption) return toast("Підпис не може бути порожнім");
  await api(`/api/practice/photos/${photoId}`, { method: "PUT", json: { caption } });
  closeModal();
  toast("Підпис оновлено");
  await renderPracticeTab();
}

function renderPracticeDocs(el) {
  el.innerHTML = `
    <div class="card">
      <div class="card-title">📘 Щоденник практики (.docx)</div>
      <p class="muted">Формує Word-документ за вимогами кафедри з усіма записами та фото-додатками і надсилає прямо в чат.</p>
      <button class="btn btn-full" onclick="generateDiaryDoc(this)">Згенерувати щоденник</button>
    </div>
    <div class="card">
      <div class="card-title">📄 Звіт із практики (.docx з ШІ)</div>
      <p class="muted">ШІ створює структуровані розділи звіту на основі твого щоденника та профілю.</p>
      <div class="field"><label>Додаткові уточнення (необов'язково)</label>
        <textarea id="rep-extra" class="textarea" placeholder="Концерти, заходи, репертуар, які варто згадати..."></textarea>
      </div>
      <div class="btn-row">
        <button class="btn btn-sec" onclick="checkReportGaps(this)">🔎 Перевірити прогалини</button>
        <button class="btn" onclick="generateReportDoc(this)">Згенерувати звіт</button>
      </div>
      <div id="gaps-box" style="margin-top:10px"></div>
    </div>
    <div class="card">
      <div class="card-title">🎤 Тези для захисту</div>
      <p class="muted">Короткий виступ на захист практики за твоїм щоденником.</p>
      <button class="btn btn-full btn-outline" onclick="generateTheses(this)">Згенерувати тези</button>
      <div id="theses-box" style="margin-top:10px"></div>
    </div>`;
}

async function generateDiaryDoc(btn) {
  btn.disabled = true; btn.textContent = "⏳ Формую .docx...";
  try {
    const r = await api("/api/practice/docs/diary", { method: "POST" });
    toast(`Надіслано в чат: ${r.filename}`);
  } catch (e) { toast(e.message); }
  finally { btn.disabled = false; btn.textContent = "Згенерувати щоденник"; }
}

async function checkReportGaps(btn) {
  btn.disabled = true;
  try {
    const extra = document.getElementById("rep-extra")?.value?.trim() || "";
    const { gaps } = await api("/api/practice/docs/gaps", { method: "POST", json: { extra } });
    const box = document.getElementById("gaps-box");
    const list = Array.isArray(gaps) ? gaps : (gaps?.questions || gaps?.gaps || []);
    box.innerHTML = list.length
      ? `<div class="muted"><b>ШІ радить уточнити:</b><ul>${list.map(x => `<li>${esc(x)}</li>`).join("")}</ul></div>`
      : `<div class="muted">✅ Даних у щоденнику достатньо для звіту!</div>`;
  } catch (e) { toast(e.message); }
  finally { btn.disabled = false; }
}

async function generateReportDoc(btn) {
  btn.disabled = true; btn.textContent = "⏳ ШІ готує звіт (30–60 с)...";
  try {
    const extra = document.getElementById("rep-extra").value.trim();
    const r = await api("/api/practice/docs/report", { method: "POST", json: { extra } });
    toast(`Звіт надіслано в чат: ${r.filename}`);
  } catch (e) { toast(e.message); }
  finally { btn.disabled = false; btn.textContent = "Згенерувати звіт"; }
}

async function generateTheses(btn) {
  btn.disabled = true; btn.textContent = "⏳ Генерую тези...";
  try {
    const extra = document.getElementById("rep-extra")?.value?.trim() || "";
    const { text } = await api("/api/practice/docs/theses", { method: "POST", json: { extra, send_to_chat: true } });
    document.getElementById("theses-box").innerHTML = `<div class="card" style="background:var(--bg-sec);white-space:pre-wrap;font-size:13px">${esc(text)}</div>`;
    toast("Тези також надіслано в чат");
  } catch (e) { toast(e.message); }
  finally { btn.disabled = false; btn.textContent = "Згенерувати тези"; }
}

async function renderPracticeNews(el) {
  const { items } = await apiCached("/api/practice/news", { onFresh: () => { if (state.tab === "practice" && state.practiceSub === "news") renderPracticeTab(); } });
  if (!items.length) {
    el.innerHTML = `<div class="card empty-state"><div class="big-ico">📢</div><div>Новин практики поки немає</div></div>`;
    return;
  }
  el.innerHTML = items.map(n => `
    <div class="card">
      <div class="small muted">${esc(n.created_at || "")} ${n.group_name ? "· " + esc(n.group_name) : "· Усі групи"}</div>
      <div class="card-title">${esc(n.title)}</div>
      <div style="white-space:pre-wrap">${esc(n.body)}</div>
      ${n.file_id ? `<div class="lesson-actions"><button class="btn btn-sm btn-sec" onclick="sendPracticeNewsAtt(${n.id})">📎 Отримати вкладення в чат</button></div>` : ""}
    </div>`).join("");
}

async function sendPracticeNewsAtt(id) {
  await api(`/api/practice/news/${id}/send_attachment`, { method: "POST" });
  toast("Вкладення надіслано в чат");
}

function renderPracticeReminders(el) {
  const r = state.boot.practice_rem;
  el.innerHTML = `
    <div class="card">
      <div class="toggle-row">
        <div>
          <div style="font-weight:600">Щоденне нагадування</div>
          <div class="muted">Нагадати зробити запис у щоденник</div>
        </div>
        <label class="switch"><input type="checkbox" ${r.diary_on ? "checked" : ""} onchange="updatePracticeRem({diary_on:this.checked})" /><span class="slider"></span></label>
      </div>
      <div class="field" style="margin-top:8px">
        <label>Час щоденного нагадування</label>
        <input type="time" class="input" value="${esc(r.diary_time)}" onchange="updatePracticeRem({diary_time:this.value})" />
      </div>
      <div class="toggle-row">
        <div>
          <div style="font-weight:600">Суботній підсумок</div>
          <div class="muted">Перевірити записи за тиждень</div>
        </div>
        <label class="switch"><input type="checkbox" ${r.sat_on ? "checked" : ""} onchange="updatePracticeRem({sat_on:this.checked})" /><span class="slider"></span></label>
      </div>
      <div class="field" style="margin-top:8px">
        <label>Час суботнього нагадування</label>
        <input type="time" class="input" value="${esc(r.sat_time)}" onchange="updatePracticeRem({sat_time:this.value})" />
      </div>
    </div>`;
}

async function updatePracticeRem(patch) {
  const { practice_rem } = await api("/api/practice/reminders", { method: "POST", json: patch });
  state.boot.practice_rem = practice_rem;
  toast("Збережено");
}

// ================================================================== ПРОФІЛЬ & НАЛАШТУВАННЯ

async function renderProfileTab() {
  const s = state.boot.settings;
  const p = state.boot.profile || {};
  const presets = [5, 10, 15, 20, 30, 45, 60];
  const offsets = new Set(s.reminder_offsets || []);

  document.getElementById("view-root").innerHTML = `
    <div class="section-heading">🔔 Нагадування та сповіщення</div>
    <div class="card">
      <div class="toggle-row">
        <div><b>Нагадування перед парами</b><div class="muted">За обрані хвилини до початку</div></div>
        <label class="switch"><input type="checkbox" ${s.reminders_on ? "checked" : ""} onchange="updateSetting({reminders_on:this.checked})" /><span class="slider"></span></label>
      </div>
      <div style="padding:10px 0;border-bottom:1px solid var(--border)">
        <div class="small muted" style="margin-bottom:6px">За скільки хвилин попереджати:</div>
        <div class="chips" style="flex-wrap:wrap">
          ${presets.map(m => `<button class="chip ${offsets.has(m) ? "active" : ""}" onclick="updateSetting({toggle_offset:${m}})">${m} хв</button>`).join("")}
        </div>
        <div class="btn-row" style="margin-top:6px">
          <input id="custom-min-inp" type="number" min="1" max="240" class="input" placeholder="Свій варіант (хв)" style="flex:2" />
          <button class="btn btn-sec btn-sm" onclick="addCustomOffset()">Додати</button>
        </div>
      </div>
      <div class="toggle-row">
        <div><b>Вечірній розклад на завтра</b><div class="muted">Щодня о 20:00</div></div>
        <label class="switch"><input type="checkbox" ${s.tomorrow_on ? "checked" : ""} onchange="updateSetting({tomorrow_on:this.checked})" /><span class="slider"></span></label>
      </div>
      <div class="toggle-row">
        <div><b>Нагадування про сесію</b><div class="muted">Напередодні о 19:00 та зранку о 08:00</div></div>
        <label class="switch"><input type="checkbox" ${s.session_on ? "checked" : ""} onchange="updateSetting({session_on:this.checked})" /><span class="slider"></span></label>
      </div>
      <div class="toggle-row">
        <div><b>Звичайні оголошення</b><div class="muted">Термінові приходять завжди</div></div>
        <label class="switch"><input type="checkbox" ${s.announcements_on ? "checked" : ""} onchange="updateSetting({announcements_on:this.checked})" /><span class="slider"></span></label>
      </div>
    </div>

    <div class="section-heading">👤 Мій профіль (для практики)</div>
    <div class="card">
      <div class="field"><label>ПІБ повністю</label><input id="pf-name" class="input" value="${esc(p.full_name || "")}" /></div>
      <div class="field">
        <label>ПІБ у родовому відмінку (кого?)</label>
        <div class="btn-row">
          <input id="pf-gen" class="input" style="flex:2" value="${esc(p.full_name_gen || "")}" />
          <button class="btn btn-sec btn-sm" onclick="autoGenitive()">✨ ШІ</button>
        </div>
      </div>
      <div class="field"><label>Курс (напр. ІІІ)</label><input id="pf-course" class="input" value="${esc(p.course || "")}" placeholder="${esc(state.boot.practice_cfg.course)}" /></div>
      <div class="field"><label>Вид практики</label><input id="pf-kind" class="input" value="${esc(p.practice_kind || "")}" placeholder="${esc(state.boot.practice_cfg.practice_kind)}" /></div>
      <div class="field"><label>Спеціалізація / ролі</label><input id="pf-spec" class="input" value="${esc(p.specialization || "")}" /></div>
      <div class="field"><label>База практики</label><input id="pf-base" class="input" value="${esc(p.practice_base || "")}" /></div>
      <div class="field"><label>Колектив</label><input id="pf-coll" class="input" value="${esc(p.collective || "")}" /></div>
      <div class="field"><label>Керівник від бази</label><input id="pf-sup" class="input" value="${esc(p.base_supervisor || "")}" /></div>
      <div class="field"><label>Керівник від кафедри</label><input id="pf-dept" class="input" value="${esc(p.dept_supervisor || "")}" placeholder="${esc(state.boot.practice_cfg.dept_supervisor || "ПІБ та посада")}" /><div class="small muted">Потрапляє на титулку щоденника й звіту. Порожньо — підставиться значення групи.</div></div>
      <button class="btn btn-full" onclick="saveProfile()">💾 Зберегти профіль</button>
    </div>

    <div class="card">
      <div class="small muted">Твій Telegram ID: <code>${state.boot.chat_id}</code></div>
      <div class="small muted">Класичний кнопковий режим доступний у чаті командою <code>/classic</code></div>
    </div>`;
}

async function updateSetting(patch) {
  try {
    const { settings } = await api("/api/settings/reminders", { method: "POST", json: patch });
    state.boot.settings = settings;
    haptic("light");
    await renderProfileTab();
  } catch (e) { toast(e.message); }
}

async function addCustomOffset() {
  const v = parseInt(document.getElementById("custom-min-inp").value, 10);
  if (!v) return;
  await updateSetting({ add_offset: v });
}

async function autoGenitive() {
  const full_name = document.getElementById("pf-name").value.trim();
  if (!full_name) return toast("Спершу введи ПІБ");
  try {
    const { full_name_gen } = await api("/api/profile/genitive", { method: "POST", json: { full_name } });
    document.getElementById("pf-gen").value = full_name_gen;
    toast("Згенеровано ШІ ✨");
  } catch (e) { toast(e.message); }
}

async function saveProfile() {
  try {
    const res = await api("/api/profile", {
      method: "POST",
      json: {
        full_name: document.getElementById("pf-name").value,
        full_name_gen: document.getElementById("pf-gen").value,
        course: document.getElementById("pf-course").value,
        practice_kind: document.getElementById("pf-kind").value,
        specialization: document.getElementById("pf-spec").value,
        practice_base: document.getElementById("pf-base").value,
        collective: document.getElementById("pf-coll").value,
        base_supervisor: document.getElementById("pf-sup").value,
        dept_supervisor: document.getElementById("pf-dept").value,
      },
    });
    state.boot.profile = res.profile;
    state.boot.profile_complete = res.profile_complete;
    haptic("medium");
    toast("Профіль збережено ✅");
  } catch (e) { toast(e.message); }
}

// ================================================================== АДМІН-ПАНЕЛЬ

async function renderAdminTab() {
  const overview = await apiCached("/api/admin/overview", { staleAfter: 20000 });
  window._adminOverview = overview;

  const subs = [["general", "⚙️ Загальне"]];
  if (hasPerm("attendance")) subs.push(["attendance", "📋 Відвідування"]);
  if (hasPerm("announce") || hasPerm("polls")) subs.push(["comm", "📣 Комунікація"]);
  if (hasPerm("practice")) subs.push(["practice", "🎼 Практика"]);
  if (state.boot.is_owner) subs.push(["system", "👑 Система"]);

  document.getElementById("view-root").innerHTML = `
    <div class="chips">${subs.map(([id, lbl]) =>
      `<button class="chip ${state.adminSub === id ? "active" : ""}" onclick="state.adminSub='${id}'; renderAdminTab()">${lbl}</button>`
    ).join("")}</div>
    <div id="admin-body"></div>`;

  const body = document.getElementById("admin-body");
  if (state.adminSub === "general") renderAdminGeneral(body, overview);
  else if (state.adminSub === "attendance") await renderAdminAttendance(body);
  else if (state.adminSub === "comm") renderAdminComm(body);
  else if (state.adminSub === "practice") await renderAdminPractice(body, overview);
  else if (state.adminSub === "system") renderAdminSystem(body, overview);
}

function renderAdminGeneral(el, ov) {
  let html = "";
  if (state.boot.is_owner) {
    html += `
      <div class="card">
        <div class="card-title">📱 Режим інтерфейсу (Бекап на кнопки)</div>
        <p class="muted" style="margin-top:0">Керує тим, як виглядає меню в боті для всіх користувачів:</p>
        <div class="btn-row">
          <button class="btn btn-sm ${ov.ui_mode === "both" ? "" : "btn-sec"}" onclick="setUiMode('both')">🔀 Обидва</button>
          <button class="btn btn-sm ${ov.ui_mode === "classic" ? "" : "btn-sec"}" onclick="setUiMode('classic')">🔘 Тільки кнопки</button>
          <button class="btn btn-sm ${ov.ui_mode === "webapp" ? "" : "btn-sec"}" onclick="setUiMode('webapp')">📱 Mini App</button>
        </div>
      </div>`;
  }
  if (hasPerm("schedule")) {
    html += `
      <div class="card">
        <div class="toggle-row">
          <div><b>🎥 Zoom у нагадуваннях</b><div class="muted">Додавати кнопку Zoom до нагадувань перед парою</div></div>
          <label class="switch"><input type="checkbox" ${ov.zoom_in_reminders ? "checked" : ""} onchange="toggleZoomRem()" /><span class="slider"></span></label>
        </div>
      </div>`;
  }
  if (hasPerm("attendance") || hasPerm("schedule")) {
    const gOpts = state.boot.groups.map(g => `<option value="${esc(g)}">${esc(g)}</option>`).join("");
    html += `
      <div class="card">
        <div class="card-title">📅 Межі семестру (для журналу)</div>
        <div class="field"><label>Група</label><select id="sem-grp" class="select">${gOpts}</select></div>
        <div class="btn-row">
          <div class="field" style="flex:1"><label>Початок</label><input id="sem-start" type="date" class="input" /></div>
          <div class="field" style="flex:1"><label>Кінець</label><input id="sem-end" type="date" class="input" /></div>
        </div>
        <button class="btn btn-full btn-sm" onclick="saveSemesterBounds()">Зберегти межі</button>
      </div>`;
  }
  el.innerHTML = html || `<div class="card muted">Обери розділ вище.</div>`;
}

async function setUiMode(mode) {
  await api("/api/admin/ui_mode", { method: "POST", json: { mode } });
  state.boot.ui_mode = mode;
  toast(`Режим змінено на: ${mode}`);
  await renderAdminTab();
}

async function toggleZoomRem() {
  const { zoom_in_reminders } = await api("/api/admin/zoom_reminders", { method: "POST" });
  toast(zoom_in_reminders ? "Zoom у нагадуваннях увімкнено" : "Zoom у нагадуваннях вимкнено");
}

async function saveSemesterBounds() {
  try {
    await api("/api/admin/semester", {
      method: "POST",
      json: {
        group: document.getElementById("sem-grp").value,
        start: document.getElementById("sem-start").value,
        end: document.getElementById("sem-end").value,
      },
    });
    toast("Межі семестру збережено ✅");
  } catch (e) { toast(e.message); }
}

async function renderAdminAttendance(el) {
  const gOpts = state.boot.groups.map(g =>
    `<option value="${esc(g)}" ${g === state.att.group ? "selected" : ""}>${esc(g)}</option>`
  ).join("");
  const data = await api(`/api/admin/attendance/day?group=${encodeURIComponent(state.att.group)}&date=${encodeURIComponent(state.att.date)}`);
  state.att.data = data;
  if (!data.lessons.find(l => l.id === state.att.lessonId)) {
    state.att.lessonId = data.lessons[0]?.id || "";
  }
  const activeLesson = data.lessons.find(l => l.id === state.att.lessonId);
  const marks = activeLesson ? (data.marks[activeLesson.id] || {}) : {};

  let studentsHtml = "";
  if (!data.students.length) {
    studentsHtml = `<div class="empty-state">Список студентів для ${esc(state.att.group)} ще не завантажено.</div>`;
  } else if (!activeLesson) {
    studentsHtml = `<div class="empty-state">На цю дату пар немає.</div>`;
  } else {
    studentsHtml = data.students.map((st, i) => {
      const m = marks[String(st.id)] || marks[st.id] || "";
      const label = m ? (data.mark_names[m] || m.toUpperCase()) : "—";
      return `
        <div class="att-row" onclick="cycleAttMark(${st.id}, '${esc(m)}')">
          <span>${i + 1}. ${esc(st.full_name)}</span>
          <span class="att-mark ${m ? "set" : ""}">${esc(label)}</span>
        </div>`;
    }).join("");
  }

  el.innerHTML = `
    <div class="card">
      <div class="btn-row" style="margin-bottom:8px">
        <select class="select" onchange="state.att.group=this.value; renderAdminTab()">${gOpts}</select>
        <input type="date" class="input" value="${state.att.date}" onchange="state.att.date=this.value; renderAdminTab()" />
      </div>
      ${data.lessons.length ? `
        <div class="chips">${data.lessons.map(l =>
          `<button class="chip ${l.id === state.att.lessonId ? "active" : ""}" onclick="state.att.lessonId='${esc(l.id)}'; renderAdminTab()">${esc(l.subject || "Пара")}</button>`
        ).join("")}</div>` : ""}
      <div class="btn-row">
        <button class="btn btn-sec btn-sm" onclick="exportAttDay()">📄 Excel за день</button>
        <button class="btn btn-sec btn-sm" onclick="exportAttSem()">📊 Excel за семестр</button>
        <button class="btn btn-sec btn-sm" onclick="openUploadRosterModal()">📥 Список .xlsx</button>
      </div>
    </div>
    <div class="card" style="padding:4px 10px">${studentsHtml}</div>`;
}

async function cycleAttMark(studentId, curMark) {
  const cycle = state.att.data.cycle;
  const next = cycle[(cycle.indexOf(curMark) + 1) % cycle.length];
  const lesson = state.att.data.lessons.find(l => l.id === state.att.lessonId);
  await api("/api/admin/attendance/mark", {
    method: "POST",
    json: {
      group: state.att.group,
      date: state.att.date,
      lesson_key: lesson.id,
      lesson_label: lesson.subject || "",
      student_id: studentId,
      mark: next,
    },
  });
  haptic("light");
  await renderAdminTab();
}

async function exportAttDay() {
  try {
    const r = await api("/api/admin/attendance/export_day", { method: "POST", json: { group: state.att.group, date: state.att.date } });
    toast(`Надіслано в чат: ${r.filename}`);
  } catch (e) { toast(e.message); }
}

async function exportAttSem() {
  try {
    const r = await api("/api/admin/attendance/export_semester", { method: "POST", json: { group: state.att.group } });
    toast(`Надіслано в чат: ${r.filename}`);
  } catch (e) { toast(e.message); }
}

function openUploadRosterModal() {
  const gOpts = state.boot.groups.map(g => `<option value="${esc(g)}">${esc(g)}</option>`).join("");
  openModal("📥 Завантажити список студентів (.xlsx)", `
    <div class="field"><label>Файл журналу .xlsx</label><input id="ros-file" type="file" accept=".xlsx" class="input" /></div>
    <div class="field"><label>Група (якщо не вказана в A2)</label><select id="ros-grp" class="select">${gOpts}</select></div>
    <button class="btn btn-full" onclick="submitRoster()">Завантажити</button>
  `);
}

async function submitRoster() {
  const f = document.getElementById("ros-file").files[0];
  if (!f) return toast("Обери файл");
  const fd = new FormData();
  fd.append("file", f);
  fd.append("group", document.getElementById("ros-grp").value);
  try {
    const r = await api("/api/admin/attendance/roster", { method: "POST", body: fd });
    closeModal();
    toast("Список оновлено: " + JSON.stringify(r.saved));
    await renderAdminTab();
  } catch (e) { toast(e.message); }
}

function renderAdminComm(el) {
  const gOpts = state.boot.groups.map(g => `<option value="${esc(g)}">${esc(g)}</option>`).join("");
  let html = "";
  if (hasPerm("announce")) {
    html += `
      <div class="card">
        <div class="card-title">📣 Оголошення групі</div>
        <div class="field"><label>Група</label><select id="ann-grp" class="select">${gOpts}</select></div>
        <div class="field"><label>Текст</label><textarea id="ann-txt" class="textarea"></textarea></div>
        <div class="btn-row">
          <button class="btn btn-sec" onclick="sendAnnounce(false)">📣 Звичайне</button>
          <button class="btn btn-danger" onclick="sendAnnounce(true)">🚨 Термінове</button>
        </div>
      </div>`;
  }
  if (hasPerm("polls")) {
    html += `
      <div class="card">
        <div class="card-title">📊 Опитування групі</div>
        <div class="field"><label>Група</label><select id="poll-grp" class="select">${gOpts}</select></div>
        <div class="field"><label>Питання</label><input id="poll-q" class="input" /></div>
        <div class="field"><label>Варіанти (по одному в рядку)</label><textarea id="poll-opts" class="textarea" placeholder="Так\nНі"></textarea></div>
        <button class="btn btn-full" onclick="sendPoll()">Розіслати опитування</button>
      </div>`;
  }
  el.innerHTML = html;
}

async function sendAnnounce(urgent) {
  try {
    await api("/api/admin/announce", {
      method: "POST",
      json: { group: document.getElementById("ann-grp").value, text: document.getElementById("ann-txt").value, urgent },
    });
    document.getElementById("ann-txt").value = "";
    toast("Оголошення розіслано ✅");
  } catch (e) { toast(e.message); }
}

async function sendPoll() {
  try {
    const options = document.getElementById("poll-opts").value.split("\n").map(s => s.trim()).filter(Boolean);
    const r = await api("/api/admin/poll", {
      method: "POST",
      json: { group: document.getElementById("poll-grp").value, question: document.getElementById("poll-q").value, options },
    });
    toast(`Опитування надіслано (${r.sent} користувачам)`);
  } catch (e) { toast(e.message); }
}

async function renderAdminPractice(el, ov) {
  const { students } = await api("/api/admin/practice/students");
  const gOpts = `<option value="">Усі групи</option>` + state.boot.groups.map(g => `<option value="${esc(g)}">${esc(g)}</option>`).join("");
  const gOnlyOpts = state.boot.groups.map(g => `<option value="${esc(g)}">${esc(g)}</option>`).join("");
  const newsList = ov.practice_news || [];
  el.innerHTML = `
    <div class="card">
      <div class="card-title">📢 Опублікувати новину практики</div>
      <div class="field"><label>Група</label><select id="pn-grp" class="select">${gOpts}</select></div>
      <div class="field"><label>Заголовок</label><input id="pn-title" class="input" /></div>
      <div class="field"><label>Текст</label><textarea id="pn-body" class="textarea"></textarea></div>
      <button class="btn btn-full" onclick="publishPracticeNews()">Опублікувати і розіслати</button>
    </div>
    <div class="card">
      <div class="card-title">🗂 Керування новинами практики (${newsList.length})</div>
      ${newsList.map(n => `
        <div class="toggle-row">
          <div><b>${esc(n.title)}</b><div class="small muted">${esc(n.group_name || "Усі групи")} · ${esc(n.created_at || "")}</div></div>
          <button class="btn btn-danger btn-sm" onclick="deleteAdminPracticeNews(${n.id})">🗑</button>
        </div>`).join("") || `<div class="muted">Новин поки немає</div>`}
    </div>
    <div class="card">
      <div class="card-title">⚙️ Налаштування практики групи</div>
      <div class="btn-row" style="margin-bottom:8px">
        <select id="pcfg-grp" class="select">${gOnlyOpts}</select>
        <button class="btn btn-sec btn-sm" onclick="openPracticeCfgModal()">Відкрити налаштування</button>
      </div>
    </div>
    <div class="card">
      <div class="card-title">👥 Студенти практики (${students.length})</div>
      ${students.map(s => `<div class="toggle-row"><div><b>${esc(s.full_name || ("ID " + s.chat_id))}</b><div class="small muted">${esc(s.group_name || "")} · ${esc(s.practice_base || "база не вказана")}</div></div><span class="badge">${s.entries_count ?? s.count ?? 0} зап.</span></div>`).join("") || `<div class="muted">Немає даних</div>`}
      <button class="btn btn-sec btn-full" style="margin-top:10px" onclick="pingNoProfile()">📣 Нагадати заповнити профіль</button>
    </div>`;
}

async function deleteAdminPracticeNews(id) {
  if (!confirm("Видалити цю новину практики?")) return;
  await api(`/api/admin/practice/news/${id}`, { method: "DELETE" });
  toast("Новину видалено");
  await renderAdminTab();
}

async function openPracticeCfgModal() {
  const group = document.getElementById("pcfg-grp").value;
  openModal(`⚙️ Налаштування практики · ${group}`, `<div class="loader-wrap"><div class="spinner"></div></div>`);
  try {
    const { cfg, labels } = await api(`/api/admin/practice/cfg?group=${encodeURIComponent(group)}`);
    const fields = Object.entries(labels).map(([k, lbl]) => `
      <div class="field"><label>${esc(lbl)}</label>
        <input class="input pcfg-inp" data-key="${esc(k)}" value="${esc(cfg[k] || "")}" />
      </div>`).join("");
    document.getElementById("modal-body").innerHTML = `${fields}<button class="btn btn-full" onclick="savePracticeCfg('${esc(group)}')">💾 Зберегти</button>`;
  } catch (e) { toast(e.message); }
}

async function savePracticeCfg(group) {
  const cfg = {};
  document.querySelectorAll(".pcfg-inp").forEach(inp => { cfg[inp.dataset.key] = inp.value; });
  await api("/api/admin/practice/cfg", { method: "POST", json: { group, cfg } });
  closeModal();
  toast("Налаштування практики збережено ✅");
}

async function publishPracticeNews() {
  try {
    await api("/api/admin/practice/news", {
      method: "POST",
      json: {
        group: document.getElementById("pn-grp").value,
        title: document.getElementById("pn-title").value,
        body: document.getElementById("pn-body").value,
        notify: true,
      },
    });
    document.getElementById("pn-title").value = "";
    document.getElementById("pn-body").value = "";
    toast("Новину опубліковано ✅");
  } catch (e) { toast(e.message); }
}

async function pingNoProfile() {
  const r = await api("/api/admin/practice/ping", { method: "POST" });
  toast(`Надіслано ${r.sent} користувачам`);
}

function renderAdminSystem(el, ov) {
  const permKeys = Object.keys(state.boot.permission_labels);
  el.innerHTML = `
    <div class="card">
      <div class="card-title">👥 Заступники та права</div>
      ${(ov.staff || []).map(st => `
        <div class="toggle-row">
          <div><code>${st.chat_id}</code><div class="small muted">${(st.permissions || []).join(", ")}</div></div>
          <button class="btn btn-danger btn-sm" onclick="revokeStaff(${st.chat_id})">Забрати</button>
        </div>`).join("") || `<div class="muted" style="margin-bottom:8px">Заступників ще немає</div>`}
      <div class="field" style="margin-top:10px"><label>chat_id користувача</label><input id="st-id" type="number" class="input" /></div>
      <div class="chips" style="flex-wrap:wrap">${permKeys.map(k =>
        `<label class="chip"><input type="checkbox" class="st-perm" value="${k}" /> ${esc(state.boot.permission_labels[k])}</label>`
      ).join("")}</div>
      <button class="btn btn-full btn-sm" onclick="saveStaff()">Зберегти права</button>
    </div>
    <div class="card">
      <div class="card-title">🛠 Розсилка оновлення бота</div>
      <div class="field"><textarea id="upd-txt" class="textarea" placeholder="Що нового в боті..."></textarea></div>
      <button class="btn btn-full" onclick="sendBotUpdate()">Розіслати всім</button>
    </div>
    <div class="card">
      <div class="card-title">🕘 Історія оновлень</div>
      ${(ov.changelog || []).map(c => `<div class="toggle-row"><div><div class="small muted">${esc(c.created_at || "")}</div><div style="white-space:pre-wrap">${esc(c.text || "")}</div></div></div>`).join("") || `<div class="muted">Історія порожня</div>`}
    </div>`;
}

async function saveStaff() {
  const chat_id = parseInt(document.getElementById("st-id").value, 10);
  const permissions = [...document.querySelectorAll(".st-perm:checked")].map(x => x.value);
  try {
    await api("/api/admin/staff", { method: "POST", json: { chat_id, permissions } });
    toast("Права оновлено");
    await renderAdminTab();
  } catch (e) { toast(e.message); }
}

async function revokeStaff(chat_id) {
  await api("/api/admin/staff", { method: "POST", json: { chat_id, permissions: [] } });
  toast("Права відкликано");
  await renderAdminTab();
}

async function sendBotUpdate() {
  const text = document.getElementById("upd-txt").value.trim();
  if (!text) return toast("Введи текст");
  const r = await api("/api/admin/update_broadcast", { method: "POST", json: { text } });
  document.getElementById("upd-txt").value = "";
  toast(`Оновлення розіслано (${r.sent} користувачам)`);
}

init();
