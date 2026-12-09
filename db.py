"""
db.py — сховище бота: групи користувачів, нотатки, лог надісланих нагадувань.

Працює через пакет `libsql`, який має практично той самий API, що й вбудований
sqlite3, але вміє підключатись і до звичайного файлу (для локальної розробки),
і до віддаленої бази Turso (для продакшену на Render, де локальний файл
стирається при кожному сні/рестарті сервісу).

Змінні середовища:
    TURSO_DATABASE_URL — напр. libsql://schedule-bot-you.turso.io (продакшн)
    TURSO_AUTH_TOKEN   — токен доступу до цієї бази
    DB_PATH            — локальний файл, якщо TURSO_DATABASE_URL не задано
                          (за замовчуванням "bot.db"; підходить лише для
                          локального тестування — на Render цей файл не
                          зберігається між рестартами)
"""

import logging
import os
from datetime import date, datetime
from zoneinfo import ZoneInfo

import libsql

TURSO_URL = os.environ.get("TURSO_DATABASE_URL")
TURSO_TOKEN = os.environ.get("TURSO_AUTH_TOKEN")
LOCAL_DB_PATH = os.environ.get("DB_PATH", "bot.db")

# Кожне нове підключення до Turso — це мережевий запит. До оптимізації одна
# дія в Telegram могла створити 5–10 таких підключень, що особливо боляче на
# безкоштовному Render. Один процес бота обробляє ці синхронні операції
# послідовно, тож з'єднання можна безпечно перевикористовувати.
_REMOTE_CONNECTION = None

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    chat_id INTEGER PRIMARY KEY,
    group_name TEXT NOT NULL,
    reminder_minutes INTEGER NOT NULL DEFAULT 15,
    reminders_on INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS notes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER NOT NULL,
    lesson_key TEXT NOT NULL,
    lesson_label TEXT NOT NULL,
    text TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sent_reminders (
    chat_id INTEGER NOT NULL,
    lesson_key TEXT NOT NULL,
    sent_date TEXT NOT NULL,
    PRIMARY KEY (chat_id, lesson_key, sent_date)
);

CREATE TABLE IF NOT EXISTS overrides (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    group_name TEXT NOT NULL,
    date TEXT NOT NULL,
    kind TEXT NOT NULL,
    base_pair TEXT,
    base_time TEXT,
    pair TEXT,
    time TEXT,
    subject TEXT,
    teacher TEXT,
    room TEXT,
    note TEXT,
    created_by INTEGER NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS individual_lessons (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER NOT NULL,
    weekday TEXT,
    date TEXT,
    time TEXT NOT NULL,
    subject TEXT NOT NULL,
    teacher TEXT,
    room TEXT,
    note TEXT,
    source TEXT NOT NULL DEFAULT 'manual',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS staff_permissions (
    chat_id INTEGER PRIMARY KEY,
    permissions TEXT NOT NULL,
    granted_by INTEGER NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS materials (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    group_name TEXT NOT NULL,
    subject TEXT NOT NULL,
    title TEXT NOT NULL,
    url TEXT NOT NULL,
    file_id TEXT,
    file_name TEXT,
    file_type TEXT,
    created_by INTEGER NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS reminder_offsets (
    chat_id INTEGER NOT NULL,
    minutes INTEGER NOT NULL,
    PRIMARY KEY (chat_id, minutes)
);

CREATE TABLE IF NOT EXISTS changelog (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    text TEXT NOT NULL,
    created_by INTEGER NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS bot_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS students (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    group_name TEXT NOT NULL,
    order_no INTEGER NOT NULL,
    full_name TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS attendance_marks (
    group_name TEXT NOT NULL,
    date TEXT NOT NULL,
    lesson_key TEXT NOT NULL,
    lesson_label TEXT NOT NULL,
    student_id INTEGER NOT NULL,
    mark TEXT NOT NULL,
    created_by INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (group_name, date, lesson_key, student_id)
);

CREATE TABLE IF NOT EXISTS semester_bounds (
    group_name TEXT PRIMARY KEY,
    start_date TEXT NOT NULL,
    end_date TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS profiles (
    chat_id INTEGER PRIMARY KEY,
    full_name TEXT,
    full_name_gen TEXT,
    course TEXT,
    practice_kind TEXT,
    specialization TEXT,
    practice_base TEXT,
    collective TEXT,
    base_supervisor TEXT,
    dept_supervisor TEXT,
    updated_at TEXT
);

CREATE TABLE IF NOT EXISTS practice_entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER NOT NULL,
    entry_date TEXT NOT NULL,
    tasks TEXT NOT NULL,
    annotation TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS practice_photos (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    entry_id INTEGER NOT NULL,
    file_id TEXT NOT NULL,
    caption TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS practice_news (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    group_name TEXT NOT NULL,
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    file_id TEXT,
    file_type TEXT,
    created_by INTEGER NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS practice_reminders (
    chat_id INTEGER PRIMARY KEY,
    diary_on INTEGER NOT NULL DEFAULT 0,
    diary_time TEXT NOT NULL DEFAULT '20:00',
    sat_on INTEGER NOT NULL DEFAULT 0,
    sat_time TEXT NOT NULL DEFAULT '14:00'
);
"""


KYIV_TZ = ZoneInfo("Europe/Kyiv")


def _today_kyiv() -> date:
    return datetime.now(KYIV_TZ).date()


def _is_transient(exc: Exception) -> bool:
    """Обрив каналу до Turso (Render «присипляє» процес — спільне з'єднання
    протухає): Hrana / connection closed / stream expired / timeout."""
    text = str(exc).lower()
    return any(k in text for k in (
        "hrana", "connection closed", "connection reset", "stream", "timed out", "timeout",
        "broken pipe", "http error", "eof",
    ))


def _reset_remote():
    global _REMOTE_CONNECTION
    try:
        if _REMOTE_CONNECTION is not None:
            _REMOTE_CONNECTION.close()
    except Exception:
        pass
    _REMOTE_CONNECTION = None


class _RetryCursor:
    """Курсор, що при обриві каналу один раз перепідключається й повторює
    запит. У libsql помилка може вилізти вже на fetch*(), а не на execute()."""

    def __init__(self, shared, sql, params):
        self._shared, self._sql, self._params = shared, sql, params
        self._cursor = self._run()

    def _run(self):
        return self._shared._raw().execute(self._sql, *self._params)

    def _retry(self, method, *a, **kw):
        try:
            return getattr(self._cursor, method)(*a, **kw)
        except Exception as e:
            if not _is_transient(e):
                raise
            logging.getLogger("db").warning("Turso: обрив зв'язку (%s) — перепідключаюсь", e)
            _reset_remote()
            self._cursor = self._run()
            return getattr(self._cursor, method)(*a, **kw)

    def fetchone(self):
        return self._retry("fetchone")

    def fetchall(self):
        return self._retry("fetchall")

    def fetchmany(self, *a):
        return self._retry("fetchmany", *a)

    def __getattr__(self, name):  # lastrowid, rowcount, description…
        return getattr(self._cursor, name)


class _SharedRemoteConnection:
    """Обгортка: старий код може викликати close(), але спільний канал Turso
    лишається відкритим для наступного запиту. Додано самовідновлення."""

    def _raw(self):
        global _REMOTE_CONNECTION
        if _REMOTE_CONNECTION is None:
            _REMOTE_CONNECTION = libsql.connect(database=TURSO_URL, auth_token=TURSO_TOKEN)
        return _REMOTE_CONNECTION

    def close(self):
        pass

    def execute(self, sql, *params):
        # libsql приймає і execute(sql, (a, b)), і execute(sql, [a, b])
        try:
            return _RetryCursor(self, sql, params)
        except Exception as e:
            if not _is_transient(e):
                raise
            _reset_remote()
            return _RetryCursor(self, sql, params)

    def commit(self):
        try:
            return self._raw().commit()
        except Exception as e:
            if _is_transient(e):
                _reset_remote()
            raise

    def __getattr__(self, name):
        return getattr(self._raw(), name)


def _connect():
    if TURSO_URL:
        return _SharedRemoteConnection()
    return libsql.connect(LOCAL_DB_PATH)


def init_db():
    conn = _connect()
    for statement in SCHEMA.strip().split(";\n\n"):
        if statement.strip():
            conn.execute(statement)
    # Безпечна міграція для вже створених баз.
    for column in (
        "tomorrow_on INTEGER NOT NULL DEFAULT 0",
        "announcements_on INTEGER NOT NULL DEFAULT 1",
        "session_on INTEGER NOT NULL DEFAULT 0",
    ):
        try:
            conn.execute(f"ALTER TABLE users ADD COLUMN {column}")
        except Exception:
            pass  # Стовпець уже існує.
    try:
        conn.execute("ALTER TABLE profiles ADD COLUMN dept_supervisor TEXT")
    except Exception:
        pass  # Стовпець уже існує.
    try:
        conn.execute("ALTER TABLE individual_lessons ADD COLUMN source TEXT NOT NULL DEFAULT 'manual'")
    except Exception:
        pass  # Стовпець уже існує.
    for column in ("file_id TEXT", "file_name TEXT", "file_type TEXT"):
        try:
            conn.execute(f"ALTER TABLE materials ADD COLUMN {column}")
        except Exception:
            pass  # Стовпець уже існує.
    # Одноразове перенесення старого одиничного reminder_minutes у нову
    # таблицю з кількома нагадуваннями — тільки для тих, у кого там ще
    # порожньо (нових користувачів це не чіпає, вони отримають лише те,
    # що самі виберуть).
    conn.execute(
        "INSERT OR IGNORE INTO reminder_offsets (chat_id, minutes) "
        "SELECT chat_id, reminder_minutes FROM users "
        "WHERE chat_id NOT IN (SELECT chat_id FROM reminder_offsets)"
    )
    conn.commit()
    conn.close()


# --------------------------------------------------------- глобальні налаштування
#
# Один спільний key-value стіл для перемикачів "на весь бот" (а не на одного
# користувача) — щоб не заводити окрему табличку під кожен майбутній тумблер.
# zoom_in_reminders — типовий приклад: коли група навчається очно, лінк на
# Zoom у нагадуванні перед парою просто не потрібен, а коли знову перейдуть
# на дистанційне — вмикається назад тим самим перемикачем, без деплою коду.


def get_setting(key: str, default: str | None = None) -> str | None:
    conn = _connect()
    row = conn.execute("SELECT value FROM bot_settings WHERE key = ?", (key,)).fetchone()
    conn.close()
    return row[0] if row else default


def set_setting(key: str, value: str):
    conn = _connect()
    conn.execute(
        "INSERT INTO bot_settings (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )
    conn.commit()
    conn.close()


def zoom_in_reminders_enabled() -> bool:
    """Увімкнено за замовчуванням (як і було раніше, до появи перемикача) —
    відсутність запису в bot_settings означає "ще ніхто не чіпав", а не
    "вимкнено"."""
    return get_setting("zoom_in_reminders", "1") == "1"


def set_zoom_in_reminders(on: bool):
    set_setting("zoom_in_reminders", "1" if on else "0")


UI_MODES = ("both", "classic", "webapp")


def get_ui_mode(default: str = "both") -> str:
    val = get_setting("ui_mode", default)
    return val if val in UI_MODES else default


def set_ui_mode(mode: str):
    if mode not in UI_MODES:
        raise ValueError(f"Unsupported ui_mode: {mode}")
    set_setting("ui_mode", mode)


def set_group(chat_id: int, group_name: str):
    conn = _connect()
    conn.execute(
        "INSERT INTO users (chat_id, group_name) VALUES (?, ?) "
        "ON CONFLICT(chat_id) DO UPDATE SET group_name = excluded.group_name",
        (chat_id, group_name),
    )
    # Дефолтне нагадування за 15 хв для новачків — не чіпає тих, у кого вже є
    # власні налаштовані офсети (INSERT OR IGNORE нічого не зробить, якщо в
    # користувача вже є хоч один рядок).
    conn.execute(
        "INSERT OR IGNORE INTO reminder_offsets (chat_id, minutes) "
        "SELECT ?, 15 WHERE NOT EXISTS (SELECT 1 FROM reminder_offsets WHERE chat_id = ?)",
        (chat_id, chat_id),
    )
    conn.commit()
    conn.close()


def get_user(chat_id: int):
    conn = _connect()
    row = conn.execute(
        "SELECT chat_id, group_name, reminder_minutes, reminders_on, tomorrow_on, announcements_on, session_on "
        "FROM users WHERE chat_id = ?",
        (chat_id,),
    ).fetchone()
    conn.close()
    if not row:
        return None
    return {
        "chat_id": row[0], "group": row[1], "reminder_minutes": row[2], "reminders_on": bool(row[3]),
        "tomorrow_on": bool(row[4]), "announcements_on": bool(row[5]), "session_on": bool(row[6]),
    }


def all_users():
    conn = _connect()
    rows = conn.execute(
        "SELECT chat_id, group_name, reminders_on FROM users WHERE reminders_on = 1"
    ).fetchall()
    conn.close()
    return [{"chat_id": r[0], "group": r[1], "reminders_on": bool(r[2])} for r in rows]


def get_reminder_offsets(chat_id: int) -> list:
    """Список хвилин 'за скільки нагадати' для користувача, за спаданням
    (напр. [15, 10, 5]). Порожній список — нагадувань не налаштовано взагалі
    (у щойно зареєстрованих буде [15] завдяки міграції/дефолту нижче)."""
    conn = _connect()
    rows = conn.execute(
        "SELECT minutes FROM reminder_offsets WHERE chat_id = ? ORDER BY minutes DESC",
        (chat_id,),
    ).fetchall()
    conn.close()
    return [r[0] for r in rows]


def add_reminder_offset(chat_id: int, minutes: int):
    conn = _connect()
    conn.execute(
        "INSERT OR IGNORE INTO reminder_offsets (chat_id, minutes) VALUES (?, ?)",
        (chat_id, minutes),
    )
    conn.commit()
    conn.close()


def remove_reminder_offset(chat_id: int, minutes: int):
    conn = _connect()
    conn.execute("DELETE FROM reminder_offsets WHERE chat_id = ? AND minutes = ?", (chat_id, minutes))
    conn.commit()
    conn.close()


def toggle_reminders(chat_id: int, on: bool):
    conn = _connect()
    conn.execute("UPDATE users SET reminders_on = ? WHERE chat_id = ?", (1 if on else 0, chat_id))
    conn.commit()
    conn.close()


def toggle_tomorrow(chat_id: int, on: bool):
    conn = _connect()
    conn.execute("UPDATE users SET tomorrow_on = ? WHERE chat_id = ?", (1 if on else 0, chat_id))
    conn.commit()
    conn.close()


def toggle_session(chat_id: int, on: bool):
    conn = _connect()
    conn.execute("UPDATE users SET session_on = ? WHERE chat_id = ?", (1 if on else 0, chat_id))
    conn.commit()
    conn.close()


def session_users():
    """Хто ввімкнув «особливі нагадування про сесію»."""
    conn = _connect()
    rows = conn.execute("SELECT chat_id, group_name FROM users WHERE session_on = 1").fetchall()
    conn.close()
    return [{"chat_id": r[0], "group": r[1]} for r in rows]


def toggle_announcements(chat_id: int, on: bool):
    conn = _connect()
    conn.execute("UPDATE users SET announcements_on = ? WHERE chat_id = ?", (1 if on else 0, chat_id))
    conn.commit()
    conn.close()


def add_note(chat_id: int, lesson_key: str, lesson_label: str, text: str):
    conn = _connect()
    conn.execute(
        "INSERT INTO notes (chat_id, lesson_key, lesson_label, text, created_at) VALUES (?, ?, ?, ?, ?)",
        (chat_id, lesson_key, lesson_label, text, _today_kyiv().isoformat()),
    )
    conn.commit()
    conn.close()


def get_notes(chat_id: int, lesson_key: str):
    conn = _connect()
    rows = conn.execute(
        "SELECT id, text, created_at FROM notes WHERE chat_id = ? AND lesson_key = ? ORDER BY id",
        (chat_id, lesson_key),
    ).fetchall()
    conn.close()
    return [{"id": r[0], "text": r[1], "created_at": r[2]} for r in rows]


def notes_for_lessons(chat_id: int, lesson_keys: list[str]):
    """Нотатки для кількох пар одним запитом.

    Turso — віддалена БД, тому один спільний запит суттєво швидший за
    окреме з'єднання для кожної пари в розкладі.
    """
    if not lesson_keys:
        return {}
    # Ключі формуються самим ботом; прибираємо дублікати, зберігаючи порядок.
    keys = list(dict.fromkeys(lesson_keys))
    placeholders = ", ".join("?" for _ in keys)
    conn = _connect()
    rows = conn.execute(
        f"SELECT id, lesson_key, text, created_at FROM notes "
        f"WHERE chat_id = ? AND lesson_key IN ({placeholders}) ORDER BY id",
        [chat_id, *keys],
    ).fetchall()
    conn.close()
    result = {key: [] for key in keys}
    for note_id, key, text, created_at in rows:
        result[key].append({"id": note_id, "text": text, "created_at": created_at})
    return result


def all_notes(chat_id: int):
    conn = _connect()
    rows = conn.execute(
        "SELECT id, lesson_label, text, created_at FROM notes WHERE chat_id = ? ORDER BY created_at DESC, id DESC",
        (chat_id,),
    ).fetchall()
    conn.close()
    return [{"id": r[0], "lesson_label": r[1], "text": r[2], "created_at": r[3]} for r in rows]


def get_note(chat_id: int, note_id: int):
    conn = _connect()
    row = conn.execute(
        "SELECT id, text, created_at FROM notes WHERE chat_id = ? AND id = ?",
        (chat_id, note_id),
    ).fetchone()
    conn.close()
    if not row:
        return None
    return {"id": row[0], "text": row[1], "created_at": row[2]}


def update_note(chat_id: int, note_id: int, text: str):
    conn = _connect()
    conn.execute(
        "UPDATE notes SET text = ? WHERE chat_id = ? AND id = ?",
        (text, chat_id, note_id),
    )
    conn.commit()
    conn.close()


def delete_note(chat_id: int, note_id: int):
    conn = _connect()
    conn.execute("DELETE FROM notes WHERE chat_id = ? AND id = ?", (chat_id, note_id))
    conn.commit()
    conn.close()


def delete_all_notes(chat_id: int):
    conn = _connect()
    conn.execute("DELETE FROM notes WHERE chat_id = ?", (chat_id,))
    conn.commit()
    conn.close()


def was_reminder_sent(chat_id: int, lesson_key: str, day_iso: str) -> bool:
    conn = _connect()
    row = conn.execute(
        "SELECT 1 FROM sent_reminders WHERE chat_id = ? AND lesson_key = ? AND sent_date = ?",
        (chat_id, lesson_key, day_iso),
    ).fetchone()
    conn.close()
    return row is not None


def mark_reminder_sent(chat_id: int, lesson_key: str, day_iso: str):
    conn = _connect()
    conn.execute(
        "INSERT OR IGNORE INTO sent_reminders (chat_id, lesson_key, sent_date) VALUES (?, ?, ?)",
        (chat_id, lesson_key, day_iso),
    )
    conn.commit()
    conn.close()


def users_in_group(group_name: str):
    """Усі користувачі групи, незалежно від того, увімкнені в них нагадування
    чи ні — використовується для розсилки повідомлень про зміни в розкладі."""
    conn = _connect()
    rows = conn.execute("SELECT chat_id FROM users WHERE group_name = ?", (group_name,)).fetchall()
    conn.close()
    return [r[0] for r in rows]


def all_registered_chat_ids():
    """Геть усі, хто хоч раз обрав групу — незалежно від групи чи
    налаштувань нагадувань/оголошень. Для розсилки новин про сам бот
    (changelog), а не про розклад конкретної групи."""
    conn = _connect()
    rows = conn.execute("SELECT chat_id FROM users").fetchall()
    conn.close()
    return [r[0] for r in rows]


def announcement_users_in_group(group_name: str):
    conn = _connect()
    rows = conn.execute(
        "SELECT chat_id FROM users WHERE group_name = ? AND announcements_on = 1", (group_name,)
    ).fetchall()
    conn.close()
    return [r[0] for r in rows]


def tomorrow_users():
    conn = _connect()
    rows = conn.execute("SELECT chat_id, group_name FROM users WHERE tomorrow_on = 1").fetchall()
    conn.close()
    return [{"chat_id": r[0], "group": r[1]} for r in rows]


# -------------------------------------------------------------- права / матеріали


def set_staff_permissions(chat_id: int, permissions: set[str], granted_by: int):
    conn = _connect()
    conn.execute(
        "INSERT INTO staff_permissions (chat_id, permissions, granted_by, created_at) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(chat_id) DO UPDATE SET permissions = excluded.permissions, granted_by = excluded.granted_by, "
        "created_at = excluded.created_at",
        (chat_id, ",".join(sorted(permissions)), granted_by, _today_kyiv().isoformat()),
    )
    conn.commit()
    conn.close()


def staff_permissions(chat_id: int) -> set[str]:
    conn = _connect()
    row = conn.execute("SELECT permissions FROM staff_permissions WHERE chat_id = ?", (chat_id,)).fetchone()
    conn.close()
    return set(filter(None, row[0].split(","))) if row else set()


def all_staff():
    conn = _connect()
    rows = conn.execute("SELECT chat_id, permissions FROM staff_permissions ORDER BY chat_id").fetchall()
    conn.close()
    return [{"chat_id": r[0], "permissions": set(filter(None, r[1].split(",")))} for r in rows]


def remove_staff(chat_id: int):
    conn = _connect()
    conn.execute("DELETE FROM staff_permissions WHERE chat_id = ?", (chat_id,))
    conn.commit()
    conn.close()


def add_material(
    group_name: str,
    subject: str,
    title: str,
    url: str,
    created_by: int,
    file_id: str | None = None,
    file_name: str | None = None,
    file_type: str | None = None,
):
    conn = _connect()
    conn.execute(
        "INSERT INTO materials (group_name, subject, title, url, file_id, file_name, file_type, created_by, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (group_name, subject, title, url or "", file_id, file_name, file_type, created_by, _today_kyiv().isoformat()),
    )
    conn.commit()
    conn.close()


def materials_for_group(group_name: str, query: str | None = None):
    conn = _connect()
    cols_sql = "id, subject, title, url, file_id, file_name, file_type"
    if query:
        rows = conn.execute(
            f"SELECT {cols_sql} FROM materials WHERE group_name = ? AND subject LIKE ? ORDER BY id DESC",
            (group_name, f"%{query}%"),
        ).fetchall()
    else:
        rows = conn.execute(
            f"SELECT {cols_sql} FROM materials WHERE group_name = ? ORDER BY subject, id DESC", (group_name,)
        ).fetchall()
    conn.close()
    cols = ["id", "subject", "title", "url", "file_id", "file_name", "file_type"]
    return [dict(zip(cols, r)) for r in rows]


def search_materials(group_name: str, query: str):
    """Пошук за НАЗВОЮ матеріалу АБО предметом (на відміну від
    materials_for_group(query=...), який шукає лише по предмету)."""
    conn = _connect()
    rows = conn.execute(
        "SELECT id, subject, title, url, file_id, file_name, file_type FROM materials "
        "WHERE group_name = ? AND (subject LIKE ? OR title LIKE ?) ORDER BY subject, id DESC",
        (group_name, f"%{query}%", f"%{query}%"),
    ).fetchall()
    conn.close()
    cols = ["id", "subject", "title", "url", "file_id", "file_name", "file_type"]
    return [dict(zip(cols, r)) for r in rows]


def material_subjects(group_name: str):
    """Список (предмет, кількість матеріалів) для групи — для меню вибору
    предмета при перегляді матеріалів."""
    conn = _connect()
    rows = conn.execute(
        "SELECT subject, COUNT(*) FROM materials WHERE group_name = ? GROUP BY subject ORDER BY subject",
        (group_name,),
    ).fetchall()
    conn.close()
    return [(r[0], r[1]) for r in rows]


def get_material(material_id: int):
    conn = _connect()
    row = conn.execute(
        "SELECT id, group_name, subject, title, url, file_id, file_name, file_type "
        "FROM materials WHERE id = ?",
        (material_id,),
    ).fetchone()
    conn.close()
    if not row:
        return None
    cols = ["id", "group_name", "subject", "title", "url", "file_id", "file_name", "file_type"]
    return dict(zip(cols, row))


def delete_material(material_id: int):
    conn = _connect()
    conn.execute("DELETE FROM materials WHERE id = ?", (material_id,))
    conn.commit()
    conn.close()


# ------------------------------------------------------------- changelog


def add_changelog_entry(text: str, created_by: int):
    conn = _connect()
    conn.execute(
        "INSERT INTO changelog (text, created_by, created_at) VALUES (?, ?, ?)",
        (text, created_by, _today_kyiv().isoformat()),
    )
    conn.commit()
    conn.close()


def recent_changelog(limit: int = 10):
    conn = _connect()
    rows = conn.execute(
        "SELECT id, text, created_at FROM changelog ORDER BY id DESC LIMIT ?", (limit,)
    ).fetchall()
    conn.close()
    return [{"id": r[0], "text": r[1], "created_at": r[2]} for r in rows]


# ------------------------------------------------------------- overrides


def add_override(
    group_name: str,
    date_str: str,
    kind: str,
    created_by: int,
    base_pair: str | None = None,
    base_time: str | None = None,
    pair: str | None = None,
    time: str | None = None,
    subject: str | None = None,
    teacher: str | None = None,
    room: str | None = None,
    note: str | None = None,
):
    conn = _connect()
    cur = conn.execute(
        "INSERT INTO overrides "
        "(group_name, date, kind, base_pair, base_time, pair, time, subject, teacher, room, note, created_by, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            group_name,
            date_str,
            kind,
            base_pair,
            base_time,
            pair,
            time,
            subject,
            teacher,
            room,
            note,
            created_by,
            _today_kyiv().isoformat(),
        ),
    )
    conn.commit()
    override_id = cur.lastrowid
    conn.close()
    return override_id


def overrides_for(group_name: str, date_str: str):
    conn = _connect()
    rows = conn.execute(
        "SELECT id, kind, base_pair, base_time, pair, time, subject, teacher, room, note "
        "FROM overrides WHERE group_name = ? AND date = ?",
        (group_name, date_str),
    ).fetchall()
    conn.close()
    cols = ["id", "kind", "base_pair", "base_time", "pair", "time", "subject", "teacher", "room", "note"]
    return [dict(zip(cols, r)) for r in rows]


def delete_override(override_id: int):
    conn = _connect()
    conn.execute("DELETE FROM overrides WHERE id = ?", (override_id,))
    conn.commit()
    conn.close()


# ------------------------------------------------------- індивідуальні заняття


def add_individual_lesson(
    chat_id: int,
    subject: str,
    time: str,
    weekday: str | None = None,
    date: str | None = None,
    teacher: str | None = None,
    room: str | None = None,
    note: str | None = None,
    source: str = "manual",
):
    conn = _connect()
    conn.execute(
        "INSERT INTO individual_lessons "
        "(chat_id, weekday, date, time, subject, teacher, room, note, source, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (chat_id, weekday, date, time, subject, teacher, room, note, source, _today_kyiv().isoformat()),
    )
    conn.commit()
    conn.close()


def individual_lessons_for(chat_id: int, weekday: str, date_str: str):
    conn = _connect()
    rows = conn.execute(
        "SELECT id, weekday, date, time, subject, teacher, room, note, source "
        "FROM individual_lessons WHERE chat_id = ? AND (weekday = ? OR date = ?)",
        (chat_id, weekday, date_str),
    ).fetchall()
    conn.close()
    cols = ["id", "weekday", "date", "time", "subject", "teacher", "room", "note", "source"]
    return [dict(zip(cols, r)) for r in rows]


def all_individual_lessons(chat_id: int):
    conn = _connect()
    rows = conn.execute(
        "SELECT id, weekday, date, time, subject, teacher, room, note, source "
        "FROM individual_lessons WHERE chat_id = ? ORDER BY id",
        (chat_id,),
    ).fetchall()
    conn.close()
    cols = ["id", "weekday", "date", "time", "subject", "teacher", "room", "note", "source"]
    return [dict(zip(cols, r)) for r in rows]


def delete_individual_lesson(chat_id: int, lesson_id: int):
    conn = _connect()
    conn.execute("DELETE FROM individual_lessons WHERE chat_id = ? AND id = ?", (chat_id, lesson_id))
    conn.commit()
    conn.close()


def delete_all_individual_lessons(chat_id: int):
    """Видаляє геть усі індивідуальні заняття користувача — і ручні, і
    імпортовані з Excel. Використовується кнопкою "Видалити всі", зокрема
    перед повторним імпортом оновленого файлу."""
    conn = _connect()
    conn.execute("DELETE FROM individual_lessons WHERE chat_id = ?", (chat_id,))
    conn.commit()
    conn.close()


def has_imported_individual_lessons(chat_id: int) -> bool:
    conn = _connect()
    row = conn.execute(
        "SELECT 1 FROM individual_lessons WHERE chat_id = ? AND source = 'import' LIMIT 1",
        (chat_id,),
    ).fetchone()
    conn.close()
    return row is not None


def replace_imported_individual_lessons(chat_id: int, lessons: list[dict]):
    """Оновлює лише заняття, створені імпортом Excel. Ручні записи лишаються."""
    conn = _connect()
    conn.execute("DELETE FROM individual_lessons WHERE chat_id = ? AND source = 'import'", (chat_id,))
    for lesson in lessons:
        conn.execute(
            "INSERT INTO individual_lessons "
            "(chat_id, weekday, date, time, subject, teacher, room, note, source, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'import', ?)",
            (
                chat_id, lesson.get("weekday"), lesson.get("date"), lesson["time"], lesson["subject"],
                lesson.get("teacher"), lesson.get("room"), lesson.get("note"), _today_kyiv().isoformat(),
            ),
        )
    conn.commit()
    conn.close()


# ------------------------------------------------------------- відвідування
#
# students       — список студентів по групі (завантажується адміном з
#                   excel-файлу журналу; при повторному завантаженні для тієї
#                   ж групи список повністю замінюється, щоб не накопичувати
#                   дублі, якщо хтось вибув чи додався).
# attendance_marks — відмітки "нема/хв/..." по кожному студенту на конкретну
#                   пару конкретного дня. lesson_key — стабільний ідентифікатор
#                   пари в межах дня (напр. "b:1" — базова пара №1, "o:5" —
#                   позачергова пара з override id=5), той самий, що й
#                   entry["id"] у build_day_entries()/group_entries_for_edit()
#                   в bot.py. PRIMARY KEY на (group, date, lesson_key, student)
#                   — повторна відмітка того самого студента просто оновлює
#                   попередню (ON CONFLICT), а не плодить рядки.


def replace_group_students(group_name: str, full_names: list[str]):
    """Повністю замінює список студентів групи (порядок = порядок у списку,
    order_no проставляється по порядку від 1). Старі відмітки відвідування
    НЕ чіпаються — вони прив'язані до student_id, який зберігається лише
    для студентів, що лишились під тим самим ім'ям на тому самому місці;
    якщо список суттєво міняється, старі відмітки просто перестануть
    з'являтись у виборі (посилання на видалений student_id)."""
    conn = _connect()
    conn.execute("DELETE FROM students WHERE group_name = ?", (group_name,))
    for i, full_name in enumerate(full_names, start=1):
        conn.execute(
            "INSERT INTO students (group_name, order_no, full_name) VALUES (?, ?, ?)",
            (group_name, i, full_name),
        )
    conn.commit()
    conn.close()


def students_for_group(group_name: str) -> list:
    conn = _connect()
    rows = conn.execute(
        "SELECT id, order_no, full_name FROM students WHERE group_name = ? ORDER BY order_no",
        (group_name,),
    ).fetchall()
    conn.close()
    return [{"id": r[0], "order_no": r[1], "full_name": r[2]} for r in rows]


def groups_with_students() -> list:
    conn = _connect()
    rows = conn.execute("SELECT DISTINCT group_name FROM students ORDER BY group_name").fetchall()
    conn.close()
    return [r[0] for r in rows]


def set_attendance_mark(
    group_name: str, date_str: str, lesson_key: str, lesson_label: str, student_id: int, mark: str, created_by: int
):
    conn = _connect()
    conn.execute(
        "INSERT INTO attendance_marks "
        "(group_name, date, lesson_key, lesson_label, student_id, mark, created_by, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(group_name, date, lesson_key, student_id) "
        "DO UPDATE SET mark = excluded.mark, created_by = excluded.created_by, created_at = excluded.created_at",
        (group_name, date_str, lesson_key, lesson_label, student_id, mark, created_by, _today_kyiv().isoformat()),
    )
    conn.commit()
    conn.close()


def clear_attendance_mark(group_name: str, date_str: str, lesson_key: str, student_id: int):
    conn = _connect()
    conn.execute(
        "DELETE FROM attendance_marks WHERE group_name = ? AND date = ? AND lesson_key = ? AND student_id = ?",
        (group_name, date_str, lesson_key, student_id),
    )
    conn.commit()
    conn.close()


def attendance_marks_for_lesson(group_name: str, date_str: str, lesson_key: str) -> dict:
    """{student_id: mark} для однієї пари одного дня."""
    conn = _connect()
    rows = conn.execute(
        "SELECT student_id, mark FROM attendance_marks WHERE group_name = ? AND date = ? AND lesson_key = ?",
        (group_name, date_str, lesson_key),
    ).fetchall()
    conn.close()
    return {r[0]: r[1] for r in rows}


def attendance_marks_for_date(group_name: str, date_str: str) -> dict:
    """{lesson_key: {student_id: mark}} — усі відмітки групи за день одразу,
    для генерації excel-файлу (один запит замість одного на кожну пару)."""
    conn = _connect()
    rows = conn.execute(
        "SELECT lesson_key, student_id, mark FROM attendance_marks WHERE group_name = ? AND date = ?",
        (group_name, date_str),
    ).fetchall()
    conn.close()
    result: dict = {}
    for lesson_key, student_id, mark in rows:
        result.setdefault(lesson_key, {})[student_id] = mark
    return result


def attendance_marks_for_range(group_name: str, start_date: str, end_date: str) -> dict:
    """{date: {lesson_key: {student_id: mark}}} — усі відмітки групи за весь
    діапазон (семестр) одним запитом, для генерації семестрового журналу
    (інакше довелось би робити окремий SELECT на кожен день семестру)."""
    conn = _connect()
    rows = conn.execute(
        "SELECT date, lesson_key, student_id, mark FROM attendance_marks "
        "WHERE group_name = ? AND date >= ? AND date <= ?",
        (group_name, start_date, end_date),
    ).fetchall()
    conn.close()
    result: dict = {}
    for date_str, lesson_key, student_id, mark in rows:
        result.setdefault(date_str, {}).setdefault(lesson_key, {})[student_id] = mark
    return result


# semester_bounds — перший і останній день семестру для групи (потрібні саме
# повні дати з роком: у schedules.json пари прив'язані лише до "дд.мм" без
# року, тому щоб зібрати послідовність реальних тижнів/дат для семестрового
# журналу, рік звідкись має задати адмін вручну, один раз на семестр).


def set_semester_bounds(group_name: str, start_date: str, end_date: str):
    conn = _connect()
    conn.execute(
        "INSERT INTO semester_bounds (group_name, start_date, end_date) VALUES (?, ?, ?) "
        "ON CONFLICT(group_name) DO UPDATE SET start_date = excluded.start_date, end_date = excluded.end_date",
        (group_name, start_date, end_date),
    )
    conn.commit()
    conn.close()


def get_semester_bounds(group_name: str):
    conn = _connect()
    row = conn.execute(
        "SELECT start_date, end_date FROM semester_bounds WHERE group_name = ?",
        (group_name,),
    ).fetchone()
    conn.close()
    if not row:
        return None
    return {"start": row[0], "end": row[1]}


# ================================================================== ПРАКТИКА
#
# Фото-додатки зберігаємо як Telegram file_id (а не файли на диску): диск на
# безкоштовному Render тимчасовий, а file_id живе в Turso разом з усім іншим.

from datetime import datetime as _dt

PRACTICE_CFG_LABELS = {
    "course": "Курс (римськими, напр. ІІІ)",
    "practice_kind": "Вид практики (навчальна / виробнича)",
    "dept_supervisor": "Керівник від кафедри (гарант освітньої програми)",
    "terms": "Терміни практики (кілька періодів — з нового рядка)",
    "year": "Рік (для «Київ – ...»)",
    "university": "Заклад",
    "department": "Кафедра",
    "specialty": "Спеціальність",
    "program": "Назва ОПП",
}


def _practice_defaults() -> dict:
    return {
        "university": "Київський національний університет культури і мистецтв",
        "department": "Кафедра музичного мистецтва",
        "specialty": "025 «Музичне мистецтво»",
        "program": "«Диригентсько-хорове мистецтво (народне)»",
        # Вимоги кафедри для ІІІ курсу (ТДН): виробнича практика, два періоди
        "course": "ІІІ",
        "practice_kind": "виробнича",
        "dept_supervisor": "",
        "terms": "з 23.11.2026 – 20.12.2026,\n04.01.2027 – 14.03.2027",
        "year": "2026",
    }


def get_practice_cfg(group: str) -> dict:
    cfg = _practice_defaults()
    for field in cfg:
        value = get_setting(f"practice:{group}:{field}")
        if value is not None and value != "":
            cfg[field] = value
    return cfg


def set_practice_cfg(group: str, field: str, value: str):
    if field not in PRACTICE_CFG_LABELS:
        raise ValueError(field)
    set_setting(f"practice:{group}:{field}", value)


# --- профіль

_PROFILE_FIELDS = (
    "full_name", "full_name_gen", "course", "practice_kind",
    "specialization", "practice_base", "collective", "base_supervisor", "dept_supervisor",
)


def get_profile(chat_id: int):
    conn = _connect()
    row = conn.execute(
        "SELECT " + ", ".join(_PROFILE_FIELDS) + " FROM profiles WHERE chat_id = ?", (chat_id,)
    ).fetchone()
    conn.close()
    if not row:
        return None
    return dict(zip(_PROFILE_FIELDS, row))


def save_profile(chat_id: int, **fields):
    """Upsert: оновлює лише передані поля."""
    fields = {k: v for k, v in fields.items() if k in _PROFILE_FIELDS}
    if not fields:
        return
    conn = _connect()
    conn.execute("INSERT OR IGNORE INTO profiles (chat_id) VALUES (?)", (chat_id,))
    sets = ", ".join(f"{k} = ?" for k in fields) + ", updated_at = ?"
    conn.execute(
        f"UPDATE profiles SET {sets} WHERE chat_id = ?",
        (*fields.values(), _dt.now(KYIV_TZ).isoformat(timespec="seconds"), chat_id),
    )
    conn.commit()
    conn.close()


def profile_is_complete(chat_id: int) -> bool:
    p = get_profile(chat_id)
    return bool(p and p.get("full_name") and p.get("full_name_gen"))


# --- записи щоденника

def add_practice_entry(chat_id: int, entry_date: str, tasks: str, annotation: str) -> int:
    conn = _connect()
    cur = conn.execute(
        "INSERT INTO practice_entries (chat_id, entry_date, tasks, annotation, created_at) VALUES (?, ?, ?, ?, ?)",
        (chat_id, entry_date, tasks, annotation, _dt.now(KYIV_TZ).isoformat(timespec="seconds")),
    )
    conn.commit()
    entry_id = cur.lastrowid
    conn.close()
    return entry_id


def _entry_row(r) -> dict:
    return {"id": r[0], "chat_id": r[1], "entry_date": r[2], "tasks": r[3], "annotation": r[4]}


def practice_entries(chat_id: int) -> list:
    conn = _connect()
    rows = conn.execute(
        "SELECT id, chat_id, entry_date, tasks, annotation FROM practice_entries "
        "WHERE chat_id = ? ORDER BY entry_date, id",
        (chat_id,),
    ).fetchall()
    conn.close()
    return [_entry_row(r) for r in rows]


def get_practice_entry(chat_id: int, entry_id: int):
    conn = _connect()
    row = conn.execute(
        "SELECT id, chat_id, entry_date, tasks, annotation FROM practice_entries WHERE id = ? AND chat_id = ?",
        (entry_id, chat_id),
    ).fetchone()
    conn.close()
    return _entry_row(row) if row else None


def update_practice_entry(chat_id: int, entry_id: int, **fields):
    fields = {k: v for k, v in fields.items() if k in ("entry_date", "tasks", "annotation")}
    if not fields:
        return
    conn = _connect()
    sets = ", ".join(f"{k} = ?" for k in fields)
    conn.execute(f"UPDATE practice_entries SET {sets} WHERE id = ? AND chat_id = ?", (*fields.values(), entry_id, chat_id))
    conn.commit()
    conn.close()


def delete_practice_entry(chat_id: int, entry_id: int):
    conn = _connect()
    conn.execute(
        "DELETE FROM practice_photos WHERE entry_id IN (SELECT id FROM practice_entries WHERE id = ? AND chat_id = ?)",
        (entry_id, chat_id),
    )
    conn.execute("DELETE FROM practice_entries WHERE id = ? AND chat_id = ?", (entry_id, chat_id))
    conn.commit()
    conn.close()


def add_practice_photo(entry_id: int, file_id: str, caption: str) -> int:
    conn = _connect()
    cur = conn.execute(
        "INSERT INTO practice_photos (entry_id, file_id, caption, created_at) VALUES (?, ?, ?, ?)",
        (entry_id, file_id, caption, _dt.now(KYIV_TZ).isoformat(timespec="seconds")),
    )
    conn.commit()
    photo_id = cur.lastrowid
    conn.close()
    return photo_id


def update_practice_photo_caption(entry_id: int, photo_id: int, caption: str):
    conn = _connect()
    conn.execute(
        "UPDATE practice_photos SET caption = ? WHERE id = ? AND entry_id = ?", (caption, photo_id, entry_id)
    )
    conn.commit()
    conn.close()


def practice_photos(entry_id: int) -> list:
    conn = _connect()
    rows = conn.execute(
        "SELECT id, file_id, caption FROM practice_photos WHERE entry_id = ? ORDER BY id", (entry_id,)
    ).fetchall()
    conn.close()
    return [{"id": r[0], "file_id": r[1], "caption": r[2]} for r in rows]


def delete_practice_photo(photo_id: int):
    conn = _connect()
    conn.execute("DELETE FROM practice_photos WHERE id = ?", (photo_id,))
    conn.commit()
    conn.close()


# --- нагадування практики

def get_practice_reminder(chat_id: int) -> dict:
    conn = _connect()
    row = conn.execute(
        "SELECT diary_on, diary_time, sat_on, sat_time FROM practice_reminders WHERE chat_id = ?", (chat_id,)
    ).fetchone()
    conn.close()
    if not row:
        return {"diary_on": False, "diary_time": "20:00", "sat_on": False, "sat_time": "14:00"}
    return {"diary_on": bool(row[0]), "diary_time": row[1], "sat_on": bool(row[2]), "sat_time": row[3]}


def set_practice_reminder(chat_id: int, **fields):
    allowed = {"diary_on", "diary_time", "sat_on", "sat_time"}
    fields = {k: (int(v) if isinstance(v, bool) else v) for k, v in fields.items() if k in allowed}
    if not fields:
        return
    conn = _connect()
    conn.execute("INSERT OR IGNORE INTO practice_reminders (chat_id) VALUES (?)", (chat_id,))
    sets = ", ".join(f"{k} = ?" for k in fields)
    conn.execute(f"UPDATE practice_reminders SET {sets} WHERE chat_id = ?", (*fields.values(), chat_id))
    conn.commit()
    conn.close()


def practice_reminder_users(kind: str) -> list:
    """kind: 'diary' або 'sat'. Повертає [{'chat_id':..., 'time': 'HH:MM'}]"""
    col_on, col_time = ("diary_on", "diary_time") if kind == "diary" else ("sat_on", "sat_time")
    conn = _connect()
    rows = conn.execute(f"SELECT chat_id, {col_time} FROM practice_reminders WHERE {col_on} = 1").fetchall()
    conn.close()
    return [{"chat_id": r[0], "time": r[1]} for r in rows]


# --- новини практики

def add_practice_news(group_name: str, title: str, body: str, created_by: int,
                      file_id: str | None = None, file_type: str | None = None) -> int:
    conn = _connect()
    cur = conn.execute(
        "INSERT INTO practice_news (group_name, title, body, file_id, file_type, created_by, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (group_name, title, body, file_id, file_type, created_by, _dt.now(KYIV_TZ).isoformat(timespec="seconds")),
    )
    conn.commit()
    news_id = cur.lastrowid
    conn.close()
    return news_id


def _news_row(r) -> dict:
    return {"id": r[0], "group_name": r[1], "title": r[2], "body": r[3],
            "file_id": r[4], "file_type": r[5], "created_at": r[6]}


_NEWS_COLS = "id, group_name, title, body, file_id, file_type, created_at"


def practice_news_page(group_name: str, offset: int, limit: int):
    """Новини для групи (її власні + для всіх '*'), від новішої до старішої."""
    conn = _connect()
    total = conn.execute(
        "SELECT COUNT(*) FROM practice_news WHERE group_name IN (?, '*')", (group_name,)
    ).fetchone()[0]
    rows = conn.execute(
        f"SELECT {_NEWS_COLS} FROM practice_news WHERE group_name IN (?, '*') "
        "ORDER BY id DESC LIMIT ? OFFSET ?",
        (group_name, limit, offset),
    ).fetchall()
    conn.close()
    return [_news_row(r) for r in rows], total


def all_practice_news(limit: int = 30) -> list:
    conn = _connect()
    rows = conn.execute(f"SELECT {_NEWS_COLS} FROM practice_news ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    conn.close()
    return [_news_row(r) for r in rows]


def get_practice_news(news_id: int):
    conn = _connect()
    row = conn.execute(f"SELECT {_NEWS_COLS} FROM practice_news WHERE id = ?", (news_id,)).fetchone()
    conn.close()
    return _news_row(row) if row else None


def delete_practice_news(news_id: int):
    conn = _connect()
    conn.execute("DELETE FROM practice_news WHERE id = ?", (news_id,))
    conn.commit()
    conn.close()


# --- адмін: список студентів

def practice_students(group_name: str) -> list:
    """Усі користувачі групи з ім'ям з профілю (якщо є) та кількістю записів."""
    conn = _connect()
    rows = conn.execute(
        "SELECT u.chat_id, p.full_name, "
        "(SELECT COUNT(*) FROM practice_entries e WHERE e.chat_id = u.chat_id) "
        "FROM users u LEFT JOIN profiles p ON p.chat_id = u.chat_id "
        "WHERE u.group_name = ? ORDER BY p.full_name IS NULL, p.full_name",
        (group_name,),
    ).fetchall()
    conn.close()
    return [{"chat_id": r[0], "full_name": r[1], "entries": r[2]} for r in rows]


def users_without_profile() -> list:
    conn = _connect()
    rows = conn.execute(
        "SELECT u.chat_id FROM users u LEFT JOIN profiles p ON p.chat_id = u.chat_id "
        "WHERE p.full_name IS NULL OR p.full_name = ''"
    ).fetchall()
    conn.close()
    return [r[0] for r in rows]
