"""
webapp_api.py — HTTP API та статика для Telegram Mini App.

Підключається до існуючого aiohttp-додатку в bot.py одним рядком:
    webapp_api.setup_routes(app, bot=bot, bot_module=sys.modules[__name__])

Усі API-запити авторизуються через HMAC-SHA256 перевірку підпису
Telegram WebApp `initData` (заголовок `X-Telegram-Init-Data`), тому
користувач автоматично ідентифікується за своїм Telegram `chat_id`
і працює з тією самою базою даних Turso (`db.py`), що й класичний бот.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import html
import io
import json
import logging
import os
import time
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import parse_qsl

from aiohttp import web
from aiogram.types import BufferedInputFile, InputMediaPhoto

import ai_service as ai
import db
import docx_generator
import practice
import practice_ai
from schedule_data import (
    DAY_NAMES,
    GROUPS,
    find_zoom,
    group_subjects,
    lessons_for_date,
    session_events_for_date,
    session_events_for_group,
)

log = logging.getLogger("schedule-bot.webapp")

MAX_PHOTOS_PER_REQUEST = 10  # = один альбом Telegram; клієнт сам ділить більші добірки на пачки

WEBAPP_DIR = Path(__file__).resolve().parent / "webapp"
INIT_DATA_MAX_AGE = 86400  # 24 години
DEV_USER_ID = os.environ.get("WEBAPP_DEV_USER_ID", "").strip()


# ------------------------------------------------------------------ авторизація

def verify_init_data(init_data: str, bot_token: str) -> dict | None:
    """Перевіряє підпис Telegram WebApp initData за алгоритмом Telegram."""
    if not init_data or not bot_token:
        return None
    try:
        parsed = dict(parse_qsl(init_data, keep_blank_values=True))
    except Exception:
        return None

    received_hash = parsed.pop("hash", None)
    if not received_hash:
        return None

    auth_date_raw = parsed.get("auth_date")
    if auth_date_raw and auth_date_raw.isdigit():
        age = int(time.time()) - int(auth_date_raw)
        if age > INIT_DATA_MAX_AGE or age < -300:
            return None

    data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(parsed.items()))
    secret_key = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
    expected_hash = hmac.new(secret_key, data_check_string.encode("utf-8"), hashlib.sha256).hexdigest()

    if not hmac.compare_digest(expected_hash, received_hash):
        return None

    user_raw = parsed.get("user")
    if not user_raw:
        return None
    try:
        user = json.loads(user_raw)
    except Exception:
        return None
    if not isinstance(user, dict) or not user.get("id"):
        return None
    return user


def _err(message: str, status: int = 400) -> web.Response:
    return web.json_response({"ok": False, "error": message}, status=status)


def _ok(data: dict | None = None) -> web.Response:
    payload = {"ok": True}
    if data is not None:
        payload.update(data)
    return web.json_response(payload)


def _parse_iso_date(raw: str | None, fallback: date) -> date:
    if not raw:
        return fallback
    try:
        return date.fromisoformat(raw.strip())
    except ValueError:
        return fallback


def _entry_with_extras(entry: dict, notes: list[dict]) -> dict:
    item = dict(entry)
    found = find_zoom(entry.get("teacher")) if not entry.get("cancelled") else None
    if found:
        surname, info = found
        item["zoom"] = {
            "surname": surname,
            "link": info.get("link"),
            "id": info.get("id"),
            "passcode": info.get("passcode"),
        }
    else:
        item["zoom"] = None
    item["notes"] = notes
    return item



class _ApiCache:
    """Легкий in-memory TTL-кеш на бекенді, щоб не ганяти зайві запити в Turso."""

    def __init__(self):
        self._store: dict[str, tuple[float, dict]] = {}

    def get(self, key: str) -> dict | None:
        item = self._store.get(key)
        if not item:
            return None
        exp, val = item
        if time.monotonic() > exp:
            self._store.pop(key, None)
            return None
        return val

    def set(self, key: str, val: dict, ttl: float = 120.0):
        # Захист від розростання пам'яті на безкоштовному Render
        if len(self._store) > 1500:
            now = time.monotonic()
            self._store = {k: v for k, v in self._store.items() if v[0] > now}
            if len(self._store) > 1200:
                self._store.clear()
        self._store[key] = (time.monotonic() + ttl, val)

    def invalidate_prefix(self, *prefixes: str):
        for k in list(self._store.keys()):
            if any(k.startswith(p) for p in prefixes):
                self._store.pop(k, None)

    def clear(self):
        self._store.clear()


# ------------------------------------------------------------------ маршрути

def setup_routes(app: web.Application, *, bot, bot_module):
    """Реєструє маршрути Mini App (статика + /api/*) у спільному aiohttp app."""

    bot_token = getattr(bot_module, "BOT_TOKEN", "") or os.environ.get("BOT_TOKEN", "")
    cache = _ApiCache()

    def inv_user(chat_id: int, *sections: str):
        if not sections:
            cache.invalidate_prefix(f"u:{chat_id}:")
        else:
            cache.invalidate_prefix(*(f"u:{chat_id}:{s}" for s in sections))

    def inv_group(group: str | None = None):
        if group:
            cache.invalidate_prefix(f"g:{group}:")
        else:
            cache.invalidate_prefix("g:")
        # Денні/календарні дані залежать від групових правок
        cache.invalidate_prefix("u:")

    def get_auth_user(request: web.Request) -> dict | None:
        init_data = request.headers.get("X-Telegram-Init-Data") or request.query.get("initData", "")
        if init_data:
            user = verify_init_data(init_data, bot_token)
            if user:
                return user
        # Локальний режим розробки (працює ТІЛЬКИ якщо явно задано WEBAPP_DEV_USER_ID)
        if DEV_USER_ID and DEV_USER_ID.lstrip("-").isdigit():
            return {"id": int(DEV_USER_ID), "first_name": "Dev", "username": "dev"}
        return None

    def require_auth(request: web.Request) -> tuple[int, dict] | None:
        u = get_auth_user(request)
        if not u:
            return None
        return int(u["id"]), u

    def _check_perm(chat_id: int, perm: str) -> bool:
        return bool(bot_module.has_permission(chat_id, perm))

    def _is_owner(chat_id: int) -> bool:
        return bool(bot_module.is_owner(chat_id))

    def _is_any_admin(chat_id: int) -> bool:
        return bool(bot_module.is_any_admin(chat_id))

    # --- Статичні файли Mini App ---

    async def serve_index(request: web.Request):
        path = WEBAPP_DIR / "index.html"
        if not path.exists():
            return web.Response(status=404, text="Mini App frontend not found")
        return web.FileResponse(
            path,
            headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
        )

    async def serve_asset(request: web.Request):
        name = request.match_info.get("name", "")
        if name not in ("styles.css", "app.js"):
            return web.Response(status=404, text="Not found")
        path = WEBAPP_DIR / name
        if not path.exists():
            return web.Response(status=404, text="Not found")
        return web.FileResponse(
            path,
            headers={"Cache-Control": "public, max-age=300, stale-while-revalidate=600"},
        )

    # --- Bootstrap / Профіль користувача ---

    async def api_bootstrap(request: web.Request):
        auth = require_auth(request)
        if not auth:
            return _err("Не вдалося підтвердити сесію Telegram. Відкрий додаток з бота.", 401)
        chat_id, tg_user = auth
        ck = f"u:{chat_id}:boot"
        cached = cache.get(ck)
        if cached is not None:
            return _ok(cached)
        user = db.get_user(chat_id)
        group = user["group"] if user else None
        perms = sorted(bot_module.PERMISSIONS) if _is_owner(chat_id) else sorted(db.staff_permissions(chat_id))
        profile = db.get_profile(chat_id) or {}
        cfg = db.get_practice_cfg(group) if group else db._practice_defaults()
        payload = {
            "chat_id": chat_id,
            "tg_user": {
                "first_name": tg_user.get("first_name", ""),
                "last_name": tg_user.get("last_name", ""),
                "username": tg_user.get("username", ""),
            },
            "registered": bool(user),
            "group": group,
            "groups": list(GROUPS),
            "today": bot_module.today_kyiv().isoformat(),
            "settings": {
                "reminders_on": user["reminders_on"] if user else True,
                "reminder_offsets": db.get_reminder_offsets(chat_id) if user else [15],
                "tomorrow_on": user["tomorrow_on"] if user else False,
                "session_on": user["session_on"] if user else False,
                "announcements_on": user["announcements_on"] if user else True,
            },
            "ui_mode": bot_module.current_ui_mode(),
            "is_owner": _is_owner(chat_id),
            "is_any_admin": _is_any_admin(chat_id),
            "permissions": perms,
            "permission_labels": bot_module.PERMISSION_LABELS,
            "ai_configured": ai.ai_configured(),
            "zoom_in_reminders": db.zoom_in_reminders_enabled(),
            "profile": profile,
            "profile_complete": db.profile_is_complete(chat_id),
            "practice_cfg": cfg,
            "practice_rem": db.get_practice_reminder(chat_id),
            "practice_cfg_labels": db.PRACTICE_CFG_LABELS,
        }
        cache.set(ck, payload, ttl=90)
        return _ok(payload)

    async def api_set_group(request: web.Request):
        auth = require_auth(request)
        if not auth:
            return _err("Unauthorized", 401)
        chat_id, _ = auth
        body = await request.json()
        group = (body.get("group") or "").strip()
        if group not in GROUPS:
            return _err("Невідома група")
        db.set_group(chat_id, group)
        inv_user(chat_id)
        return _ok({"group": group})

    # --- Розклад, Календар, Сесія, Найближчі, Пошук ---

    async def api_day(request: web.Request):
        auth = require_auth(request)
        if not auth:
            return _err("Unauthorized", 401)
        chat_id, _ = auth
        user = db.get_user(chat_id)
        if not user:
            return _err("Спершу обери групу", 400)
        group = user["group"]
        d = _parse_iso_date(request.query.get("date"), bot_module.today_kyiv())
        ck = f"u:{chat_id}:day:{group}:{d.isoformat()}"
        cached = cache.get(ck)
        if cached is not None:
            return _ok(cached)
        entries = bot_module.build_day_entries(chat_id, group, d)
        notes_map = db.notes_for_lessons(chat_id, [e["note_key"] for e in entries])
        enriched = [_entry_with_extras(e, notes_map.get(e["note_key"], [])) for e in entries]
        payload = {
            "date": d.isoformat(),
            "display_date": d.strftime("%d.%m.%Y"),
            "day_name": DAY_NAMES[d.weekday()],
            "group": group,
            "entries": enriched,
        }
        cache.set(ck, payload, ttl=120)
        return _ok(payload)

    async def api_calendar(request: web.Request):
        auth = require_auth(request)
        if not auth:
            return _err("Unauthorized", 401)
        chat_id, _ = auth
        user = db.get_user(chat_id)
        if not user:
            return _err("Спершу обери групу")
        group = user["group"]
        today = bot_module.today_kyiv()
        try:
            year = int(request.query.get("year", today.year))
            month = int(request.query.get("month", today.month))
            first_day = date(year, month, 1)
        except Exception:
            year, month = today.year, today.month
            first_day = date(year, month, 1)

        ck = f"u:{chat_id}:cal:{group}:{year}-{month:02d}"
        cached = cache.get(ck)
        if cached is not None:
            return _ok(cached)
        ind_all = db.all_individual_lessons(chat_id)
        days_info = {}
        d = first_day
        while d.month == month:
            day_name = DAY_NAMES[d.weekday()]
            date_str = d.strftime("%d.%m")
            base_cnt = len(lessons_for_date(group, d))
            ses_cnt = len(session_events_for_date(group, d))
            ind_cnt = sum(1 for il in ind_all if il.get("weekday") == day_name or il.get("date") == date_str)
            days_info[d.isoformat()] = {
                "count": base_cnt + ses_cnt + ind_cnt,
                "has_session": ses_cnt > 0,
                "has_individual": ind_cnt > 0,
            }
            d += timedelta(days=1)
        payload = {"year": year, "month": month, "days": days_info}
        cache.set(ck, payload, ttl=300)
        return _ok(payload)

    async def api_session(request: web.Request):
        auth = require_auth(request)
        if not auth:
            return _err("Unauthorized", 401)
        chat_id, _ = auth
        user = db.get_user(chat_id)
        if not user:
            return _err("Спершу обери групу")
        group = user["group"]
        ck = f"g:{group}:session"
        cached = cache.get(ck)
        if cached is not None:
            return _ok(cached)
        dates = sorted({e["date"] for e in session_events_for_group(group)})
        days = []
        for iso in dates:
            d = date.fromisoformat(iso)
            entries = bot_module.session_entries(group, d)
            days.append({
                "date": iso,
                "display_date": d.strftime("%d.%m.%Y"),
                "day_name": DAY_NAMES[d.weekday()],
                "entries": [_entry_with_extras(e, []) for e in entries],
            })
        payload = {"group": group, "days": days}
        cache.set(ck, payload, ttl=300)
        return _ok(payload)

    async def api_upcoming(request: web.Request):
        auth = require_auth(request)
        if not auth:
            return _err("Unauthorized", 401)
        chat_id, _ = auth
        user = db.get_user(chat_id)
        if not user:
            return _err("Спершу обери групу")
        group = user["group"]
        try:
            week_offset = max(0, min(int(request.query.get("week", 0)), bot_module.MAX_UPCOMING_WEEKS))
        except ValueError:
            week_offset = 0

        today = bot_module.today_kyiv()
        week_start = today - timedelta(days=today.weekday()) + timedelta(days=7 * week_offset)
        week_end = week_start + timedelta(days=6)
        from_date = max(today, week_start)

        items = []
        d = from_date
        while d <= week_end:
            for lesson, matches in lessons_for_date(group, d):
                important = [
                    m for m in matches
                    if m["pk"]
                    or m["type"] in ("сем", "пк")
                    or (m["type"] == "пр" and bot_module.subject_has_lectures(group, lesson.get("subject")))
                ]
                if important:
                    items.append({
                        "date": d.isoformat(),
                        "display_date": d.strftime("%d.%m"),
                        "day_name": DAY_NAMES[d.weekday()],
                        "pair": lesson.get("pair"),
                        "time": lesson.get("time"),
                        "subject": lesson.get("subject"),
                        "teacher": lesson.get("teacher"),
                        "room": lesson.get("room"),
                        "type_line": bot_module.type_line_for(important),
                    })
            d += timedelta(days=1)

        return _ok({
            "group": group,
            "week_offset": week_offset,
            "max_weeks": bot_module.MAX_UPCOMING_WEEKS,
            "range_label": f"{week_start.strftime('%d.%m')} — {week_end.strftime('%d.%m')}",
            "items": items,
        })

    async def api_search(request: web.Request):
        auth = require_auth(request)
        if not auth:
            return _err("Unauthorized", 401)
        chat_id, _ = auth
        user = db.get_user(chat_id)
        if not user:
            return _err("Спершу обери групу")
        query = (request.query.get("q") or "").strip().lower()
        if len(query) < 2:
            return _ok({"results": []})
        group = user["group"]
        today = bot_module.today_kyiv()
        results = []
        for offset in range(14):
            d = today + timedelta(days=offset)
            for e in bot_module.build_day_entries(chat_id, group, d):
                if e.get("cancelled"):
                    continue
                haystack = " ".join(str(e.get(k) or "") for k in ("subject", "teacher", "room", "note")).lower()
                if query in haystack:
                    results.append({
                        "date": d.isoformat(),
                        "display_date": d.strftime("%d.%m"),
                        "day_name": DAY_NAMES[d.weekday()],
                        "entry": _entry_with_extras(e, []),
                    })
                    if len(results) >= 30:
                        return _ok({"results": results})
        return _ok({"results": results})

    # --- Нотатки ---

    async def api_notes_list(request: web.Request):
        auth = require_auth(request)
        if not auth:
            return _err("Unauthorized", 401)
        chat_id, _ = auth
        return _ok({"notes": db.all_notes(chat_id)})

    async def api_notes_add(request: web.Request):
        auth = require_auth(request)
        if not auth:
            return _err("Unauthorized", 401)
        chat_id, _ = auth
        body = await request.json()
        lesson_key = (body.get("lesson_key") or "").strip()
        lesson_label = (body.get("lesson_label") or "").strip()
        text = (body.get("text") or "").strip()
        if not lesson_key or not text:
            return _err("Текст нотатки порожній")
        note_id = db.add_note(chat_id, lesson_key, lesson_label or "Пара", text)
        inv_user(chat_id, "day:")
        return _ok({"id": note_id})

    async def api_notes_update(request: web.Request):
        auth = require_auth(request)
        if not auth:
            return _err("Unauthorized", 401)
        chat_id, _ = auth
        note_id = int(request.match_info["id"])
        body = await request.json()
        text = (body.get("text") or "").strip()
        if not text:
            return _err("Текст нотатки порожній")
        inv_user(chat_id, "day:")
        if not db.update_note(chat_id, note_id, text):
            return _err("Нотатку не знайдено", 404)
        return _ok()

    async def api_notes_delete(request: web.Request):
        auth = require_auth(request)
        if not auth:
            return _err("Unauthorized", 401)
        chat_id, _ = auth
        note_id = int(request.match_info["id"])
        db.delete_note(chat_id, note_id)
        inv_user(chat_id, "day:")
        return _ok()

    async def api_notes_delete_all(request: web.Request):
        auth = require_auth(request)
        if not auth:
            return _err("Unauthorized", 401)
        chat_id, _ = auth
        count = db.delete_all_notes(chat_id)
        inv_user(chat_id, "day:")
        return _ok({"deleted": count})

    # --- Індивідуальні заняття ---

    async def api_individual_list(request: web.Request):
        auth = require_auth(request)
        if not auth:
            return _err("Unauthorized", 401)
        chat_id, _ = auth
        lessons = db.all_individual_lessons(chat_id)
        return _ok({
            "lessons": lessons,
            "has_import": any(l.get("source") == "import" for l in lessons),
        })

    async def api_individual_add(request: web.Request):
        auth = require_auth(request)
        if not auth:
            return _err("Unauthorized", 401)
        chat_id, _ = auth
        body = await request.json()
        subject = (body.get("subject") or "").strip()
        when = (body.get("when") or "").strip()
        time_str = (body.get("time") or "").strip()
        teacher = (body.get("teacher") or "").strip() or None
        room = (body.get("room") or "").strip() or None
        if not subject or not when or not time_str:
            return _err("Заповни предмет, день/дату та час")

        weekday = bot_module._weekday_in(when)
        date_str = None if weekday else bot_module._date_in(when)
        if not weekday and not date_str:
            return _err("Вкажи день тижня (напр. Понеділок) або дату ДД.ММ")

        lesson_id = db.add_individual_lesson(
            chat_id,
            subject=subject,
            time=time_str,
            weekday=weekday,
            date=date_str,
            teacher=teacher,
            room=room,
        )
        inv_user(chat_id, "day:", "cal:")
        return _ok({"id": lesson_id})

    async def api_individual_delete(request: web.Request):
        auth = require_auth(request)
        if not auth:
            return _err("Unauthorized", 401)
        chat_id, _ = auth
        db.delete_individual_lesson(chat_id, int(request.match_info["id"]))
        inv_user(chat_id, "day:", "cal:")
        return _ok()

    async def api_individual_delete_all(request: web.Request):
        auth = require_auth(request)
        if not auth:
            return _err("Unauthorized", 401)
        chat_id, _ = auth
        count = db.delete_all_individual_lessons(chat_id)
        inv_user(chat_id, "day:", "cal:")
        return _ok({"deleted": count})

    async def api_individual_import_preview(request: web.Request):
        auth = require_auth(request)
        if not auth:
            return _err("Unauthorized", 401)
        reader = await request.multipart()
        file_bytes = None
        surname = ""
        while True:
            part = await reader.next()
            if part is None:
                break
            if part.name == "file":
                file_bytes = await part.read(decode=False)
            elif part.name == "surname":
                surname = (await part.text()).strip()
        if not file_bytes:
            return _err("Файл Excel не завантажено")
        if len(surname) < 2:
            return _err("Введи прізвище (мінімум 2 літери)")
        try:
            lessons = await asyncio.to_thread(bot_module._import_schedule_from_excel, file_bytes, surname)
        except Exception as e:
            return _err(f"Не вдалося прочитати Excel: {e}")
        return _ok({"lessons": lessons})

    async def api_individual_import_confirm(request: web.Request):
        auth = require_auth(request)
        if not auth:
            return _err("Unauthorized", 401)
        chat_id, _ = auth
        body = await request.json()
        lessons = body.get("lessons") or []
        if not lessons:
            return _err("Немає занять для збереження")
        count = db.replace_imported_individual_lessons(chat_id, lessons)
        inv_user(chat_id, "day:", "cal:")
        return _ok({"saved": count})

    # --- Матеріали ---

    async def api_materials_list(request: web.Request):
        auth = require_auth(request)
        if not auth:
            return _err("Unauthorized", 401)
        chat_id, _ = auth
        user = db.get_user(chat_id)
        if not user:
            return _err("Спершу обери групу")
        group = user["group"]
        q = (request.query.get("q") or "").strip() or None
        subject = (request.query.get("subject") or "").strip() or None
        items = db.search_materials(group, q) if q else db.materials_for_group(group, subject)
        return _ok({
            "group": group,
            "subjects": db.material_subjects(group),
            "schedule_subjects": group_subjects(group),
            "materials": items,
        })

    async def api_materials_add(request: web.Request):
        auth = require_auth(request)
        if not auth:
            return _err("Unauthorized", 401)
        chat_id, _ = auth
        if not _check_perm(chat_id, "materials"):
            return _err("Потрібне право materials", 403)
        user = db.get_user(chat_id)
        if not user:
            return _err("Спершу обери групу")

        if request.content_type.startswith("multipart/"):
            reader = await request.multipart()
            subject = title = url = file_name = ""
            file_bytes = None
            while True:
                part = await reader.next()
                if part is None:
                    break
                if part.name == "subject":
                    subject = (await part.text()).strip()
                elif part.name == "title":
                    title = (await part.text()).strip()
                elif part.name == "url":
                    url = (await part.text()).strip()
                elif part.name == "file":
                    file_name = part.filename or "material"
                    file_bytes = await part.read(decode=False)
            file_id = file_type = None
            if file_bytes:
                sent = await bot.send_document(
                    chat_id,
                    BufferedInputFile(file_bytes, filename=file_name),
                    caption=f"📚 Матеріал збережено: {subject} — {title}",
                )
                file_id = sent.document.file_id if sent.document else None
                file_type = "document"
        else:
            body = await request.json()
            subject = (body.get("subject") or "").strip()
            title = (body.get("title") or "").strip()
            url = (body.get("url") or "").strip()
            file_id = file_name = file_type = None

        if not subject or not title or (not url and not file_id):
            return _err("Заповни предмет, назву і посилання (або прикріпи файл)")
        mid = db.add_material(
            user["group"], subject, title, url or None, chat_id,
            file_id=file_id, file_name=file_name or None, file_type=file_type,
        )
        return _ok({"id": mid})

    async def api_materials_send(request: web.Request):
        auth = require_auth(request)
        if not auth:
            return _err("Unauthorized", 401)
        chat_id, _ = auth
        mat = db.get_material(int(request.match_info["id"]))
        if not mat:
            return _err("Матеріал не знайдено", 404)
        caption = f"📚 <b>{html.escape(mat['subject'])}</b> — {html.escape(mat['title'])}"
        if mat.get("file_id"):
            ftype = mat.get("file_type") or "document"
            if ftype == "photo":
                await bot.send_photo(chat_id, mat["file_id"], caption=caption)
            elif ftype == "audio":
                await bot.send_audio(chat_id, mat["file_id"], caption=caption)
            elif ftype == "video":
                await bot.send_video(chat_id, mat["file_id"], caption=caption)
            else:
                await bot.send_document(chat_id, mat["file_id"], caption=caption)
        elif mat.get("url"):
            await bot.send_message(chat_id, f"{caption}\n{mat['url']}")
        return _ok()

    async def api_materials_delete(request: web.Request):
        auth = require_auth(request)
        if not auth:
            return _err("Unauthorized", 401)
        chat_id, _ = auth
        if not _check_perm(chat_id, "materials"):
            return _err("Потрібне право materials", 403)
        db.delete_material(int(request.match_info["id"]))
        return _ok()

    # --- Редагування розкладу групи (admin: schedule) ---

    async def api_edit_day(request: web.Request):
        auth = require_auth(request)
        if not auth:
            return _err("Unauthorized", 401)
        chat_id, _ = auth
        if not _check_perm(chat_id, "schedule"):
            return _err("Потрібне право schedule", 403)
        user = db.get_user(chat_id)
        if not user:
            return _err("Спершу обери групу")
        d = _parse_iso_date(request.query.get("date"), bot_module.today_kyiv())
        entries = bot_module.group_entries_for_edit(user["group"], d)
        return _ok({"date": d.isoformat(), "group": user["group"], "entries": entries})

    async def api_edit_cancel(request: web.Request):
        auth = require_auth(request)
        if not auth:
            return _err("Unauthorized", 401)
        chat_id, _ = auth
        if not _check_perm(chat_id, "schedule"):
            return _err("Потрібне право schedule", 403)
        user = db.get_user(chat_id)
        body = await request.json()
        d = _parse_iso_date(body.get("date"), bot_module.today_kyiv())
        idx = int(body.get("idx", -1))
        entries = bot_module.group_entries_for_edit(user["group"], d)
        if idx < 0 or idx >= len(entries):
            return _err("Пару не знайдено", 404)
        e = entries[idx]
        db.add_override(
            user["group"], d.strftime("%d.%m"), "cancel", chat_id,
            base_pair=e.get("orig_pair") or e.get("pair"),
            base_time=e.get("orig_time") or e.get("time"),
        )
        inv_group(user["group"])
        await bot_module.broadcast_group(
            user["group"],
            f"⛔ <b>Скасовано пару</b> на {d.strftime('%d.%m')}:\n"
            f"🕐 {html.escape(str(e.get('time') or ''))} — {html.escape(str(e.get('subject') or ''))}",
        )
        return _ok()

    async def api_edit_change(request: web.Request):
        auth = require_auth(request)
        if not auth:
            return _err("Unauthorized", 401)
        chat_id, _ = auth
        if not _check_perm(chat_id, "schedule"):
            return _err("Потрібне право schedule", 403)
        user = db.get_user(chat_id)
        body = await request.json()
        d = _parse_iso_date(body.get("date"), bot_module.today_kyiv())
        idx = int(body.get("idx", -1))
        entries = bot_module.group_entries_for_edit(user["group"], d)
        if idx < 0 or idx >= len(entries):
            return _err("Пару не знайдено", 404)
        e = entries[idx]
        db.add_override(
            user["group"], d.strftime("%d.%m"), "change", chat_id,
            base_pair=e.get("orig_pair") or e.get("pair"),
            base_time=e.get("orig_time") or e.get("time"),
            subject=(body.get("subject") or "").strip() or None,
            time=(body.get("time") or "").strip() or None,
            teacher=(body.get("teacher") or "").strip() or None,
            room=(body.get("room") or "").strip() or None,
            note=(body.get("note") or "").strip() or None,
        )
        inv_group(user["group"])
        await bot_module.broadcast_group(
            user["group"],
            f"✏️ <b>Зміна в розкладі</b> на {d.strftime('%d.%m')}:\n"
            f"{html.escape((body.get('subject') or e.get('subject') or '').strip())} "
            f"({html.escape((body.get('time') or e.get('time') or '').strip())})",
        )
        return _ok()

    async def api_edit_add(request: web.Request):
        auth = require_auth(request)
        if not auth:
            return _err("Unauthorized", 401)
        chat_id, _ = auth
        if not _check_perm(chat_id, "schedule"):
            return _err("Потрібне право schedule", 403)
        user = db.get_user(chat_id)
        body = await request.json()
        d = _parse_iso_date(body.get("date"), bot_module.today_kyiv())
        subject = (body.get("subject") or "").strip()
        time_str = (body.get("time") or "").strip()
        if not subject or not time_str:
            return _err("Вкажи назву та час пари")
        db.add_override(
            user["group"], d.strftime("%d.%m"), "add", chat_id,
            subject=subject,
            time=time_str,
            teacher=(body.get("teacher") or "").strip() or None,
            room=(body.get("room") or "").strip() or None,
        )
        inv_group(user["group"])
        await bot_module.broadcast_group(
            user["group"],
            f"➕ <b>Додано пару</b> на {d.strftime('%d.%m')}:\n"
            f"🕐 {html.escape(time_str)} — {html.escape(subject)}",
        )
        return _ok()

    async def api_edit_revert(request: web.Request):
        auth = require_auth(request)
        if not auth:
            return _err("Unauthorized", 401)
        chat_id, _ = auth
        if not _check_perm(chat_id, "schedule"):
            return _err("Потрібне право schedule", 403)
        user = db.get_user(chat_id)
        body = await request.json()
        override_id = int(body.get("override_id", 0))
        if not override_id:
            return _err("Не вказано override_id")
        db.delete_override(override_id)
        inv_group(user["group"])
        await bot_module.broadcast_group(user["group"], "↩️ <b>Повернуто базовий розклад</b> (редагування скасовано).")
        return _ok()

    # --- Налаштування ---

    async def api_settings_update(request: web.Request):
        auth = require_auth(request)
        if not auth:
            return _err("Unauthorized", 401)
        chat_id, _ = auth
        if not db.get_user(chat_id):
            return _err("Спершу обери групу")
        body = await request.json()
        if "reminders_on" in body:
            db.toggle_reminders(chat_id, bool(body["reminders_on"]))
        if "tomorrow_on" in body:
            db.toggle_tomorrow(chat_id, bool(body["tomorrow_on"]))
        if "session_on" in body:
            db.toggle_session(chat_id, bool(body["session_on"]))
        if "announcements_on" in body:
            db.toggle_announcements(chat_id, bool(body["announcements_on"]))
        if "toggle_offset" in body:
            minutes = int(body["toggle_offset"])
            if not (1 <= minutes <= 240):
                return _err("Хвилини мають бути від 1 до 240")
            current = set(db.get_reminder_offsets(chat_id))
            if minutes in current:
                db.remove_reminder_offset(chat_id, minutes)
            else:
                db.add_reminder_offset(chat_id, minutes)
        if "add_offset" in body:
            minutes = int(body["add_offset"])
            if not (1 <= minutes <= 240):
                return _err("Хвилини мають бути від 1 до 240")
            db.add_reminder_offset(chat_id, minutes)

        inv_user(chat_id, "boot")
        user = db.get_user(chat_id)
        return _ok({
            "settings": {
                "reminders_on": user["reminders_on"],
                "reminder_offsets": db.get_reminder_offsets(chat_id),
                "tomorrow_on": user["tomorrow_on"],
                "session_on": user["session_on"],
                "announcements_on": user["announcements_on"],
            }
        })

    # --- Профіль & Практика ---

    async def api_profile_save(request: web.Request):
        auth = require_auth(request)
        if not auth:
            return _err("Unauthorized", 401)
        chat_id, _ = auth
        body = await request.json()
        allowed = {
            "full_name", "full_name_gen", "course", "practice_kind",
            "specialization", "practice_base", "collective", "base_supervisor", "dept_supervisor",
        }
        payload = {k: (str(v).strip() if v is not None else "") for k, v in body.items() if k in allowed}
        if payload:
            db.save_profile(chat_id, **payload)
            inv_user(chat_id, "boot")
        return _ok({
            "profile": db.get_profile(chat_id) or {},
            "profile_complete": db.profile_is_complete(chat_id),
        })

    async def api_profile_genitive(request: web.Request):
        auth = require_auth(request)
        if not auth:
            return _err("Unauthorized", 401)
        body = await request.json()
        full_name = (body.get("full_name") or "").strip()
        if not full_name:
            return _err("Введи ПІБ")
        if not ai.ai_configured():
            return _err("ШІ не налаштований (GEMINI_API_KEY)")
        try:
            gen = await ai.to_genitive_fio(full_name)
        except Exception as e:
            return _err(f"Помилка ШІ: {e}")
        return _ok({"full_name_gen": gen})

    async def api_practice_entries(request: web.Request):
        auth = require_auth(request)
        if not auth:
            return _err("Unauthorized", 401)
        chat_id, _ = auth
        ck = f"u:{chat_id}:practice_entries"
        cached = cache.get(ck)
        if cached is not None:
            return _ok(cached)
        entries = db.practice_entries(chat_id)
        for e in entries:
            e["photos"] = db.practice_photos(e["id"])
        payload = {"entries": entries}
        cache.set(ck, payload, ttl=180)
        return _ok(payload)

    async def api_practice_ai_analyze(request: web.Request):
        auth = require_auth(request)
        if not auth:
            return _err("Unauthorized", 401)
        chat_id, _ = auth
        if not ai.ai_configured():
            return _err("ШІ не налаштований (GEMINI_API_KEY)")
        body = await request.json()
        raw = (body.get("raw") or "").strip()
        if not raw:
            return _err("Опиши, що робив(ла) на практиці")
        if os.environ.get("PRACTICE_SKIP_ANALYSIS") == "1":
            return _ok({"analysis": {"questions": []}})
        profile, cfg = practice._ctx(chat_id)
        try:
            history = practice_ai.history_context(chat_id, raw, (body.get("entry_date") or "").strip() or None)
            questions = await practice_ai.analyze_entry(profile, cfg, raw, history)
        except Exception as e:
            return _err(f"Помилка ШІ: {e}")
        return _ok({"analysis": {"questions": questions or []}})

    async def api_practice_ai_generate(request: web.Request):
        auth = require_auth(request)
        if not auth:
            return _err("Unauthorized", 401)
        chat_id, _ = auth
        if not ai.ai_configured():
            return _err("ШІ не налаштований (GEMINI_API_KEY)")
        body = await request.json()
        entry_date = (body.get("entry_date") or bot_module.today_kyiv().isoformat()).strip()
        raw = (body.get("raw") or "").strip()
        answers = (body.get("answers") or "").strip()
        extra = (body.get("extra") or "").strip()
        if not raw:
            return _err("Порожній опис")
        desc = raw
        if answers:
            desc += "\nВідповіді на уточнення: " + answers
        if extra:
            desc += "\nДодаткові побажання: " + extra
        desc = desc[:6000]
        profile, cfg = practice._ctx(chat_id)
        try:
            history = practice_ai.history_context(chat_id, desc, entry_date)
            draft = await practice_ai.generate_entry(profile, cfg, practice.fmt_ua(entry_date), desc, history)
        except Exception as e:
            return _err(f"Помилка ШІ: {e}")
        return _ok({"draft": draft})

    async def api_practice_entry_create(request: web.Request):
        auth = require_auth(request)
        if not auth:
            return _err("Unauthorized", 401)
        chat_id, _ = auth
        body = await request.json()
        entry_date = (body.get("entry_date") or bot_module.today_kyiv().isoformat()).strip()
        tasks = (body.get("tasks") or "").strip()
        annotation = (body.get("annotation") or "").strip()
        if not tasks:
            return _err("Поле виконаних робіт порожнє")
        entry_id = db.add_practice_entry(chat_id, entry_date, tasks, annotation)
        inv_user(chat_id, "practice_entries")
        return _ok({"id": entry_id})

    async def api_practice_entry_update(request: web.Request):
        auth = require_auth(request)
        if not auth:
            return _err("Unauthorized", 401)
        chat_id, _ = auth
        entry_id = int(request.match_info["id"])
        body = await request.json()
        db.update_practice_entry(
            chat_id, entry_id,
            **{k: v for k, v in body.items() if k in ("entry_date", "tasks", "annotation")},
        )
        inv_user(chat_id, "practice_entries")
        return _ok()

    async def api_practice_entry_delete(request: web.Request):
        auth = require_auth(request)
        if not auth:
            return _err("Unauthorized", 401)
        chat_id, _ = auth
        db.delete_practice_entry(chat_id, int(request.match_info["id"]))
        inv_user(chat_id, "practice_entries")
        return _ok()

    async def api_practice_photo_upload(request: web.Request):
        auth = require_auth(request)
        if not auth:
            return _err("Unauthorized", 401)
        chat_id, _ = auth
        entry_id = int(request.match_info["id"])
        entry = db.get_practice_entry(chat_id, entry_id)
        if not entry:
            return _err("Запис не знайдено", 404)
        # Кілька фото в одному запиті: частини "photo" повторюються, а "caption" після
        # фото — його підпис (порожній → автопідпис). Старий клієнт із одним фото працює як раніше.
        reader = await request.multipart()
        items: list = []  # [{"bytes", "filename", "caption"}]
        while True:
            part = await reader.next()
            if part is None:
                break
            if part.name == "photo":
                data = await part.read(decode=False)
                if data:
                    items.append({"bytes": data, "filename": part.filename or "photo.jpg", "caption": ""})
            elif part.name == "caption" and items:
                items[-1]["caption"] = (await part.text()).strip()[:300]
        if not items:
            return _err("Фото не передано")
        if len(items) > MAX_PHOTOS_PER_REQUEST:
            return _err(f"За раз можна не більше {MAX_PHOTOS_PER_REQUEST} фото")

        for it in items:
            it["caption"] = it["caption"] or practice._auto_caption(entry)

        # Telegram потрібен лише щоб отримати file_id (диск Render тимчасовий). Кілька фото
        # шлемо одним альбомом — це 1 запит і 1 «повідомлення» в чаті замість N окремих.
        file_ids: list = []
        try:
            if len(items) == 1:
                sent = await bot.send_photo(
                    chat_id,
                    BufferedInputFile(items[0]["bytes"], filename=items[0]["filename"]),
                    caption=f"📷 Фото-додаток збережено до запису {entry['entry_date']}: {items[0]['caption']}"[:1024],
                )
                file_ids.append(sent.photo[-1].file_id)
            else:
                for start in range(0, len(items), 10):  # ліміт альбому Telegram — 10
                    chunk = items[start:start + 10]
                    media = [
                        InputMediaPhoto(
                            media=BufferedInputFile(it["bytes"], filename=it["filename"]),
                            caption=(f"📷 Збережено до запису {entry['entry_date']}: {len(items)} фото" if i == 0 and start == 0 else None),
                        )
                        for i, it in enumerate(chunk)
                    ]
                    sent_msgs = await bot.send_media_group(chat_id, media)
                    file_ids.extend(m.photo[-1].file_id for m in sent_msgs)
        except Exception as e:
            log.exception("Завантаження фото-додатків")
            return _err(f"Не вдалось завантажити фото: {e}")

        if len(file_ids) != len(items):
            log.error("Фото-додатки: надіслано %s, отримано file_id %s", len(items), len(file_ids))
            return _err("Telegram прийняв не всі фото — спробуй ще раз")

        saved = []
        for it, file_id in zip(items, file_ids):
            photo_id = db.add_practice_photo(entry_id, file_id, it["caption"])
            saved.append({"id": photo_id, "file_id": file_id, "caption": it["caption"]})
        inv_user(chat_id, "practice_entries")
        first = saved[0]
        return _ok({"id": first["id"], "file_id": first["file_id"], "caption": first["caption"],
                    "photos": saved, "count": len(saved)})

    async def api_practice_photo_delete(request: web.Request):
        auth = require_auth(request)
        if not auth:
            return _err("Unauthorized", 401)
        chat_id, _ = auth
        photo_id = int(request.match_info["id"])
        # Перевіряємо, що фото належить запису цього користувача
        owned = any(
            any(p["id"] == photo_id for p in db.practice_photos(e["id"]))
            for e in db.practice_entries(chat_id)
        )
        if not owned:
            return _err("Фото не знайдено", 404)
        db.delete_practice_photo(photo_id)
        inv_user(chat_id, "practice_entries")
        return _ok()

    async def api_practice_photo_caption(request: web.Request):
        auth = require_auth(request)
        if not auth:
            return _err("Unauthorized", 401)
        chat_id, _ = auth
        photo_id = int(request.match_info["id"])
        body = await request.json()
        caption = (body.get("caption") or "").strip()
        if not caption:
            return _err("Підпис порожній")
        entry_id = None
        for e in db.practice_entries(chat_id):
            if any(p["id"] == photo_id for p in db.practice_photos(e["id"])):
                entry_id = e["id"]
                break
        if not entry_id:
            return _err("Фото не знайдено", 404)
        db.update_practice_photo_caption(entry_id, photo_id, caption)
        inv_user(chat_id, "practice_entries")
        return _ok()

    async def api_practice_doc_diary(request: web.Request):
        auth = require_auth(request)
        if not auth:
            return _err("Unauthorized", 401)
        chat_id, _ = auth
        if not db.profile_is_complete(chat_id):
            return _err("Спершу заповни профіль (ПІБ та родовий відмінок)")
        try:
            entries, failed = await practice._collect_entries_with_photos(bot, chat_id)
            if not entries:
                return _err("У щоденнику ще немає жодного запису")
            profile, cfg = practice._ctx(chat_id)
            data = await asyncio.to_thread(docx_generator.build_diary, profile, cfg, entries)
            fname = f"Щоденник_практики_{practice.surname(profile)}.docx"
            caption = f"📘 <b>Щоденник практики</b> ({len(entries)} записів)"
            if failed:
                caption += f"\n⚠️ {failed} фото не вдалося завантажити."
            await bot.send_document(
                chat_id,
                BufferedInputFile(data, filename=fname),
                caption=caption,
            )
            return _ok({"filename": fname, "sent_to_chat": True, "failed_photos": failed})
        except Exception as e:
            log.exception("api_practice_doc_diary error")
            return _err(f"Помилка формування щоденника: {e}", 500)

    async def api_practice_doc_gaps(request: web.Request):
        auth = require_auth(request)
        if not auth:
            return _err("Unauthorized", 401)
        chat_id, _ = auth
        body = await request.json() if request.can_read_body else {}
        extra = (body.get("extra") or "").strip() if isinstance(body, dict) else ""
        entries = db.practice_entries(chat_id)
        if not entries:
            return _err("У щоденнику ще немає записів")
        try:
            gaps = practice_ai.detect_gaps(entries, extra)
        except Exception as e:
            return _err(f"Помилка перевірки: {e}")
        return _ok({"gaps": gaps})

    async def api_practice_doc_report(request: web.Request):
        auth = require_auth(request)
        if not auth:
            return _err("Unauthorized", 401)
        chat_id, _ = auth
        if not db.profile_is_complete(chat_id):
            return _err("Спершу заповни профіль")
        if not ai.ai_configured():
            return _err("ШІ не налаштований (GEMINI_API_KEY)")
        body = await request.json()
        extra = (body.get("extra") or "").strip()
        try:
            entries, failed = await practice._collect_entries_with_photos(bot, chat_id)
            if not entries:
                return _err("У щоденнику ще немає записів")
            profile, cfg = practice._ctx(chat_id)
            sections = await practice_ai.generate_report_sections(profile, cfg, entries, extra)
            data = await asyncio.to_thread(docx_generator.build_report, profile, cfg, sections, entries)
        except Exception as e:
            log.exception("api_practice_doc_report error")
            return _err(f"Помилка генерації звіту: {e}")
        fname = f"Звіт_з_практики_{practice.surname(profile)}.docx"
        await bot.send_document(
            chat_id,
            BufferedInputFile(data, filename=fname),
            caption=f"📄 <b>Звіт із практики</b> готовий!",
        )
        return _ok({"filename": fname, "sent_to_chat": True})

    async def api_practice_doc_theses(request: web.Request):
        auth = require_auth(request)
        if not auth:
            return _err("Unauthorized", 401)
        chat_id, _ = auth
        if not db.profile_is_complete(chat_id):
            return _err("Спершу заповни профіль")
        if not ai.ai_configured():
            return _err("ШІ не налаштований (GEMINI_API_KEY)")
        body = await request.json()
        extra = (body.get("extra") or "").strip()
        send_to_chat = bool(body.get("send_to_chat", False))
        entries = db.practice_entries(chat_id)
        if not entries:
            return _err("У щоденнику ще немає записів")
        profile, cfg = practice._ctx(chat_id)
        try:
            text = await practice_ai.generate_theses(profile, cfg, entries, extra)
        except Exception as e:
            return _err(f"Помилка генерації тез: {e}")
        if send_to_chat:
            for chunk in practice.chunks(text):
                await bot.send_message(chat_id, html.escape(chunk))
        return _ok({"text": text})

    async def api_practice_news(request: web.Request):
        auth = require_auth(request)
        if not auth:
            return _err("Unauthorized", 401)
        chat_id, _ = auth
        user = db.get_user(chat_id)
        group = user["group"] if user else None
        offset = int(request.query.get("offset", 0))
        items, total = db.practice_news_page(group, offset=offset, limit=20)
        return _ok({"items": items, "total": total})

    async def api_practice_news_send_att(request: web.Request):
        auth = require_auth(request)
        if not auth:
            return _err("Unauthorized", 401)
        chat_id, _ = auth
        news = db.get_practice_news(int(request.match_info["id"]))
        if not news or not news.get("file_id"):
            return _err("Вкладення не знайдено", 404)
        if news.get("file_type") == "photo":
            await bot.send_photo(chat_id, news["file_id"], caption=news.get("title") or "")
        else:
            await bot.send_document(chat_id, news["file_id"], caption=news.get("title") or "")
        return _ok()

    async def api_practice_reminders(request: web.Request):
        auth = require_auth(request)
        if not auth:
            return _err("Unauthorized", 401)
        chat_id, _ = auth
        body = await request.json()
        db.set_practice_reminder(chat_id, **body)
        inv_user(chat_id, "boot")
        return _ok({"practice_rem": db.get_practice_reminder(chat_id)})

    # --- Адмін-панель ---

    async def api_admin_overview(request: web.Request):
        auth = require_auth(request)
        if not auth:
            return _err("Unauthorized", 401)
        chat_id, _ = auth
        if not _is_any_admin(chat_id):
            return _err("Немає адмін-прав", 403)
        semester = {g: db.get_semester_bounds(g) for g in GROUPS}
        return _ok({
            "ui_mode": bot_module.current_ui_mode(),
            "zoom_in_reminders": db.zoom_in_reminders_enabled(),
            "groups_with_students": db.groups_with_students(),
            "semester": semester,
            "staff": db.all_staff() if _is_owner(chat_id) else [],
            "changelog": db.recent_changelog(10) if _is_owner(chat_id) else [],
            "practice_news": db.all_practice_news(20) if _check_perm(chat_id, "practice") else [],
        })

    async def api_admin_ui_mode(request: web.Request):
        auth = require_auth(request)
        if not auth:
            return _err("Unauthorized", 401)
        chat_id, _ = auth
        if not _is_owner(chat_id):
            return _err("Лише головний адмін може змінювати режим інтерфейсу", 403)
        body = await request.json()
        mode = (body.get("mode") or "").strip()
        if mode not in db.UI_MODES:
            return _err("Допустимі режими: both, classic, webapp")
        db.set_ui_mode(mode)
        cache.clear()
        await bot_module.sync_menu_button()
        return _ok({"ui_mode": bot_module.current_ui_mode()})

    async def api_admin_zoom_toggle(request: web.Request):
        auth = require_auth(request)
        if not auth:
            return _err("Unauthorized", 401)
        chat_id, _ = auth
        if not _check_perm(chat_id, "schedule"):
            return _err("Потрібне право schedule", 403)
        new_val = not db.zoom_in_reminders_enabled()
        db.set_zoom_in_reminders(new_val)
        cache.clear()
        return _ok({"zoom_in_reminders": new_val})

    async def api_admin_announce(request: web.Request):
        auth = require_auth(request)
        if not auth:
            return _err("Unauthorized", 401)
        chat_id, _ = auth
        if not _check_perm(chat_id, "announce"):
            return _err("Потрібне право announce", 403)
        body = await request.json()
        group = (body.get("group") or "").strip()
        text = (body.get("text") or "").strip()
        urgent = bool(body.get("urgent", False))
        if group not in GROUPS or not text:
            return _err("Обери групу та введи текст")
        prefix = "🚨 <b>Термінове оголошення</b>" if urgent else "📣 <b>Оголошення</b>"
        msg = f"{prefix} ({html.escape(group)}):\n\n{html.escape(text)}"
        if urgent:
            await bot_module.broadcast_group(group, msg)
        else:
            await bot_module.broadcast_announcement(group, msg)
        return _ok()

    async def api_admin_poll(request: web.Request):
        auth = require_auth(request)
        if not auth:
            return _err("Unauthorized", 401)
        chat_id, _ = auth
        if not _check_perm(chat_id, "polls"):
            return _err("Потрібне право polls", 403)
        body = await request.json()
        group = (body.get("group") or "").strip()
        question = (body.get("question") or "").strip()
        options = [str(o).strip() for o in (body.get("options") or []) if str(o).strip()]
        if group not in GROUPS or not question or len(options) < 2:
            return _err("Потрібна група, питання і щонайменше 2 варіанти")
        sent = 0
        for uid in db.users_in_group(group):
            try:
                await bot.send_poll(uid, question=question, options=options[:10], is_anonymous=False)
                sent += 1
            except Exception:
                pass
        return _ok({"sent": sent})

    async def api_admin_semester(request: web.Request):
        auth = require_auth(request)
        if not auth:
            return _err("Unauthorized", 401)
        chat_id, _ = auth
        if not (_check_perm(chat_id, "attendance") or _check_perm(chat_id, "schedule")):
            return _err("Потрібне право attendance або schedule", 403)
        body = await request.json()
        group = (body.get("group") or "").strip()
        start_s = (body.get("start") or "").strip()
        end_s = (body.get("end") or "").strip()
        if group not in GROUPS or not start_s or not end_s:
            return _err("Вкажи групу, початок і кінець семестру")
        db.set_semester_bounds(group, start_s, end_s)
        return _ok({"group": group, "start": start_s, "end": end_s})

    # --- Відвідування (admin: attendance) ---

    async def api_att_roster(request: web.Request):
        auth = require_auth(request)
        if not auth:
            return _err("Unauthorized", 401)
        chat_id, _ = auth
        if not _check_perm(chat_id, "attendance"):
            return _err("Потрібне право attendance", 403)
        reader = await request.multipart()
        file_bytes = None
        fallback_group = ""
        while True:
            part = await reader.next()
            if part is None:
                break
            if part.name == "file":
                file_bytes = await part.read(decode=False)
            elif part.name == "group":
                fallback_group = (await part.text()).strip()
        if not file_bytes:
            return _err("Завантаж .xlsx файл журналу")
        parsed = await asyncio.to_thread(bot_module.parse_roster_workbook, file_bytes)
        if not parsed:
            return _err("Не вдалося знайти колонку студентів у файлі")
        saved = {}
        for grp, names in parsed.items():
            target_grp = fallback_group if (grp == "" and fallback_group) else grp
            if not target_grp:
                continue
            db.replace_group_students(target_grp, names)
            saved[target_grp] = len(names)
        if not saved:
            return _err("Не визначено назву групи — вкажи групу вручну")
        return _ok({"saved": saved})

    async def api_att_day(request: web.Request):
        auth = require_auth(request)
        if not auth:
            return _err("Unauthorized", 401)
        chat_id, _ = auth
        if not _check_perm(chat_id, "attendance"):
            return _err("Потрібне право attendance", 403)
        group = (request.query.get("group") or "").strip()
        d = _parse_iso_date(request.query.get("date"), bot_module.today_kyiv())
        students = db.students_for_group(group)
        lessons = bot_module.att_lessons_for_day(group, d)
        marks_by_lesson = {}
        for l in lessons:
            marks_by_lesson[l["id"]] = db.attendance_marks_for_lesson(group, d.isoformat(), l["id"])
        return _ok({
            "group": group,
            "date": d.isoformat(),
            "students": students,
            "lessons": lessons,
            "marks": marks_by_lesson,
            "cycle": bot_module.ATT_MARK_CYCLE,
            "mark_names": bot_module.ATT_MARK_NAMES,
        })

    async def api_att_mark(request: web.Request):
        auth = require_auth(request)
        if not auth:
            return _err("Unauthorized", 401)
        chat_id, _ = auth
        if not _check_perm(chat_id, "attendance"):
            return _err("Потрібне право attendance", 403)
        body = await request.json()
        group = body["group"]
        iso = body["date"]
        lesson_key = body["lesson_key"]
        lesson_label = body.get("lesson_label", "")
        student_id = int(body["student_id"])
        mark = (body.get("mark") or "").strip()
        if not mark:
            db.clear_attendance_mark(group, iso, lesson_key, student_id)
        else:
            db.set_attendance_mark(group, iso, lesson_key, lesson_label, student_id, mark, chat_id)
        return _ok({"mark": mark})

    async def api_att_export_day(request: web.Request):
        auth = require_auth(request)
        if not auth:
            return _err("Unauthorized", 401)
        chat_id, _ = auth
        if not _check_perm(chat_id, "attendance"):
            return _err("Потрібне право attendance", 403)
        body = await request.json()
        group = body["group"]
        d = _parse_iso_date(body.get("date"), bot_module.today_kyiv())
        students = db.students_for_group(group)
        lessons = bot_module.att_lessons_for_journal(group, d)
        marks = db.attendance_marks_for_date(group, d.isoformat())
        data = await asyncio.to_thread(bot_module.build_attendance_excel, group, d, lessons, students, marks)
        fname = f"Відвідування_{group}_{d.isoformat()}.xlsx"
        await bot.send_document(chat_id, BufferedInputFile(data, filename=fname), caption=f"📋 Журнал {group} за {d.strftime('%d.%m.%Y')}")
        return _ok({"filename": fname})

    async def api_att_export_semester(request: web.Request):
        auth = require_auth(request)
        if not auth:
            return _err("Unauthorized", 401)
        chat_id, _ = auth
        if not _check_perm(chat_id, "attendance"):
            return _err("Потрібне право attendance", 403)
        body = await request.json()
        group = body["group"]
        bounds = db.get_semester_bounds(group)
        if not bounds:
            return _err("Спершу задай межі семестру для цієї групи")
        start_d = date.fromisoformat(bounds[0])
        end_d = date.fromisoformat(bounds[1])
        students = db.students_for_group(group)
        weeks = bot_module.semester_weeks(start_d, end_d)
        marks = db.attendance_marks_for_range(group, start_d.isoformat(), end_d.isoformat())
        data = await asyncio.to_thread(bot_module.build_attendance_excel_semester, group, weeks, students, marks)
        fname = f"Журнал_семестр_{group}.xlsx"
        await bot.send_document(chat_id, BufferedInputFile(data, filename=fname), caption=f"📊 Семестровий журнал {group}")
        return _ok({"filename": fname})

    # --- Практика Адмін (admin: practice) ---

    async def api_admin_practice_news_create(request: web.Request):
        auth = require_auth(request)
        if not auth:
            return _err("Unauthorized", 401)
        chat_id, _ = auth
        if not _check_perm(chat_id, "practice"):
            return _err("Потрібне право practice", 403)
        body = await request.json()
        group = (body.get("group") or "").strip() or None
        title = (body.get("title") or "").strip()
        text = (body.get("body") or "").strip()
        notify = bool(body.get("notify", True))
        if not title or not text:
            return _err("Вкажи заголовок і текст")
        nid = db.add_practice_news(group, title, text, chat_id)
        if notify:
            recipients = db.users_in_group(group) if group else db.all_registered_chat_ids()
            msg = f"🎼 <b>Новина практики: {html.escape(title)}</b>\n\n{html.escape(text)}"
            await bot_module._broadcast_to(recipients, msg)
        return _ok({"id": nid})

    async def api_admin_practice_news_delete(request: web.Request):
        auth = require_auth(request)
        if not auth:
            return _err("Unauthorized", 401)
        chat_id, _ = auth
        if not _check_perm(chat_id, "practice"):
            return _err("Потрібне право practice", 403)
        db.delete_practice_news(int(request.match_info["id"]))
        return _ok()

    async def api_admin_practice_students(request: web.Request):
        auth = require_auth(request)
        if not auth:
            return _err("Unauthorized", 401)
        chat_id, _ = auth
        if not _check_perm(chat_id, "practice"):
            return _err("Потрібне право practice", 403)
        group = (request.query.get("group") or "").strip() or None
        return _ok({"students": db.practice_students(group)})

    async def api_admin_practice_cfg(request: web.Request):
        auth = require_auth(request)
        if not auth:
            return _err("Unauthorized", 401)
        chat_id, _ = auth
        if not _check_perm(chat_id, "practice"):
            return _err("Потрібне право practice", 403)
        if request.method == "GET":
            group = (request.query.get("group") or GROUPS[0]).strip()
            return _ok({"group": group, "cfg": db.get_practice_cfg(group), "labels": db.PRACTICE_CFG_LABELS})
        body = await request.json()
        group = (body.get("group") or "").strip()
        values = body.get("cfg") or {}
        for k, v in values.items():
            if k in db.PRACTICE_CFG_LABELS:
                db.set_practice_cfg(group, k, str(v).strip())
        return _ok({"cfg": db.get_practice_cfg(group)})

    async def api_admin_practice_ping(request: web.Request):
        auth = require_auth(request)
        if not auth:
            return _err("Unauthorized", 401)
        chat_id, _ = auth
        if not _check_perm(chat_id, "practice"):
            return _err("Потрібне право practice", 403)
        ids = db.users_without_profile()
        await bot_module._broadcast_to(
            ids,
            "🎼 <b>Нагадування по практиці</b>\n\nБудь ласка, заповни свій профіль у розділі «👤 Мій профіль» (ПІБ, база практики, спеціалізація).",
        )
        return _ok({"sent": len(ids)})

    # --- Система (owner) ---

    async def api_admin_staff(request: web.Request):
        auth = require_auth(request)
        if not auth:
            return _err("Unauthorized", 401)
        chat_id, _ = auth
        if not _is_owner(chat_id):
            return _err("Лише головний адмін", 403)
        body = await request.json()
        target_id = int(body.get("chat_id", 0))
        if not target_id:
            return _err("Вкажи коректний chat_id")
        perms = [p for p in (body.get("permissions") or []) if p in bot_module.PERMISSIONS]
        if perms:
            db.set_staff_permissions(target_id, set(perms), chat_id)
        else:
            db.remove_staff(target_id)
        return _ok({"staff": db.all_staff()})

    async def api_admin_update_broadcast(request: web.Request):
        auth = require_auth(request)
        if not auth:
            return _err("Unauthorized", 401)
        chat_id, _ = auth
        if not _is_owner(chat_id):
            return _err("Лише головний адмін", 403)
        body = await request.json()
        text = (body.get("text") or "").strip()
        if not text:
            return _err("Введи текст оновлення")
        db.add_changelog_entry(text, chat_id)
        ids = db.all_registered_chat_ids()
        await bot_module._broadcast_to(ids, f"🛠 <b>Оновлення бота</b>\n\n{html.escape(text)}")
        return _ok({"sent": len(ids)})

    # Реєстрація маршрутів
    app.router.add_get("/webapp", serve_index)
    app.router.add_get("/webapp/", serve_index)
    app.router.add_get("/webapp/{name}", serve_asset)

    app.router.add_get("/api/bootstrap", api_bootstrap)
    app.router.add_post("/api/group", api_set_group)

    app.router.add_get("/api/day", api_day)
    app.router.add_get("/api/calendar", api_calendar)
    app.router.add_get("/api/session", api_session)
    app.router.add_get("/api/upcoming", api_upcoming)
    app.router.add_get("/api/search", api_search)

    app.router.add_get("/api/notes", api_notes_list)
    app.router.add_post("/api/notes", api_notes_add)
    app.router.add_put("/api/notes/{id}", api_notes_update)
    app.router.add_delete("/api/notes/{id}", api_notes_delete)
    app.router.add_delete("/api/notes", api_notes_delete_all)

    app.router.add_get("/api/individual", api_individual_list)
    app.router.add_post("/api/individual", api_individual_add)
    app.router.add_delete("/api/individual/{id}", api_individual_delete)
    app.router.add_delete("/api/individual", api_individual_delete_all)
    app.router.add_post("/api/individual/import/preview", api_individual_import_preview)
    app.router.add_post("/api/individual/import/confirm", api_individual_import_confirm)

    app.router.add_get("/api/materials", api_materials_list)
    app.router.add_post("/api/materials", api_materials_add)
    app.router.add_post("/api/materials/{id}/send", api_materials_send)
    app.router.add_delete("/api/materials/{id}", api_materials_delete)

    app.router.add_get("/api/edit/day", api_edit_day)
    app.router.add_post("/api/edit/cancel", api_edit_cancel)
    app.router.add_post("/api/edit/change", api_edit_change)
    app.router.add_post("/api/edit/add", api_edit_add)
    app.router.add_post("/api/edit/revert", api_edit_revert)

    app.router.add_post("/api/settings/reminders", api_settings_update)

    app.router.add_post("/api/profile", api_profile_save)
    app.router.add_post("/api/profile/genitive", api_profile_genitive)

    app.router.add_get("/api/practice/entries", api_practice_entries)
    app.router.add_post("/api/practice/ai/analyze", api_practice_ai_analyze)
    app.router.add_post("/api/practice/ai/generate", api_practice_ai_generate)
    app.router.add_post("/api/practice/entries", api_practice_entry_create)
    app.router.add_put("/api/practice/entries/{id}", api_practice_entry_update)
    app.router.add_delete("/api/practice/entries/{id}", api_practice_entry_delete)
    app.router.add_post("/api/practice/entries/{id}/photos", api_practice_photo_upload)
    app.router.add_delete("/api/practice/photos/{id}", api_practice_photo_delete)
    app.router.add_put("/api/practice/photos/{id}", api_practice_photo_caption)
    app.router.add_post("/api/practice/docs/diary", api_practice_doc_diary)
    app.router.add_post("/api/practice/docs/gaps", api_practice_doc_gaps)
    app.router.add_post("/api/practice/docs/report", api_practice_doc_report)
    app.router.add_post("/api/practice/docs/theses", api_practice_doc_theses)
    app.router.add_get("/api/practice/news", api_practice_news)
    app.router.add_post("/api/practice/news/{id}/send_attachment", api_practice_news_send_att)
    app.router.add_post("/api/practice/reminders", api_practice_reminders)

    app.router.add_get("/api/admin/overview", api_admin_overview)
    app.router.add_post("/api/admin/ui_mode", api_admin_ui_mode)
    app.router.add_post("/api/admin/zoom_reminders", api_admin_zoom_toggle)
    app.router.add_post("/api/admin/announce", api_admin_announce)
    app.router.add_post("/api/admin/poll", api_admin_poll)
    app.router.add_post("/api/admin/semester", api_admin_semester)

    app.router.add_post("/api/admin/attendance/roster", api_att_roster)
    app.router.add_get("/api/admin/attendance/day", api_att_day)
    app.router.add_post("/api/admin/attendance/mark", api_att_mark)
    app.router.add_post("/api/admin/attendance/export_day", api_att_export_day)
    app.router.add_post("/api/admin/attendance/export_semester", api_att_export_semester)

    app.router.add_post("/api/admin/practice/news", api_admin_practice_news_create)
    app.router.add_delete("/api/admin/practice/news/{id}", api_admin_practice_news_delete)
    app.router.add_get("/api/admin/practice/students", api_admin_practice_students)
    app.router.add_get("/api/admin/practice/cfg", api_admin_practice_cfg)
    app.router.add_post("/api/admin/practice/cfg", api_admin_practice_cfg)
    app.router.add_post("/api/admin/practice/ping", api_admin_practice_ping)

    app.router.add_post("/api/admin/staff", api_admin_staff)
    app.router.add_post("/api/admin/update_broadcast", api_admin_update_broadcast)

    log.info("Telegram Mini App API та фронтенд підключено на /webapp та /api/*")
