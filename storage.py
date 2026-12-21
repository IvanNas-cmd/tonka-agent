"""
SQLite storage for proactive reminders, background watchers, and personal ledger.
"""

import os
import re
import time
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("TONKA_DB_PATH", os.path.join(BASE_DIR, "tonka_data.db"))
TZ = ZoneInfo("Europe/Minsk")


@contextmanager
def _conn():
    c = sqlite3.connect(DB_PATH, timeout=15.0)
    c.row_factory = sqlite3.Row
    try:
        with c:
            yield c
    finally:
        c.close()


def init_db() -> None:
    with _conn() as c:
        c.executescript(
            """
            CREATE TABLE IF NOT EXISTS reminders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER NOT NULL,
                thread_id INTEGER,
                text TEXT NOT NULL,
                when_spec TEXT NOT NULL,
                next_fire_ts INTEGER NOT NULL,
                recurring TEXT DEFAULT '',
                active INTEGER DEFAULT 1,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS watchers (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER NOT NULL,
                thread_id INTEGER,
                kind TEXT NOT NULL,
                target TEXT NOT NULL,
                interval_min INTEGER DEFAULT 15,
                last_hash TEXT DEFAULT '',
                last_preview TEXT DEFAULT '',
                last_check_ts INTEGER DEFAULT 0,
                active INTEGER DEFAULT 1,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS ledger (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                category TEXT NOT NULL,
                amount REAL DEFAULT 0,
                currency TEXT DEFAULT 'BYN',
                text TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            """
        )


def parse_when(when_spec: str) -> tuple[int | None, str]:
    """
    Parse when_spec in Europe/Minsk into (next_fire_ts, recurring_rule).
    Supports: '+20m', '+2h', '18:30', '2026-12-01 09:00', 'daily 08:15', 'weekdays 08:15', 'every 30m'.
    """
    s = when_spec.strip().lower()
    now = datetime.now(TZ)

    # Relative +Xm / +Xh
    m_rel = re.fullmatch(r"\+(\d+)\s*(m|min|мин|h|hr|ч)", s)
    if m_rel:
        val = int(m_rel.group(1))
        unit = m_rel.group(2)
        delta = timedelta(minutes=val) if unit.startswith("m") or unit.startswith("м") else timedelta(hours=val)
        return int((now + delta).timestamp()), ""

    # Recurring every Xm / Xh
    m_every = re.fullmatch(r"every\s+(\d+)\s*(m|min|h|hr)", s)
    if m_every:
        val = max(2, int(m_every.group(1)))
        unit = m_every.group(2)
        delta = timedelta(minutes=val) if unit.startswith("m") else timedelta(hours=val)
        return int((now + delta).timestamp()), f"every:{int(delta.total_seconds())}"

    # Recurring daily/weekdays HH:MM
    m_rec = re.fullmatch(r"(daily|weekdays)\s+(\d{1,2}):(\d{2})", s)
    if m_rec:
        kind, hh, mm = m_rec.group(1), int(m_rec.group(2)), int(m_rec.group(3))
        dt = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if dt <= now:
            dt += timedelta(days=1)
        if kind == "weekdays":
            while dt.weekday() >= 5:
                dt += timedelta(days=1)
        return int(dt.timestamp()), f"{kind}:{hh:02d}:{mm:02d}"

    # One-shot HH:MM
    m_hm = re.fullmatch(r"(\d{1,2}):(\d{2})", s)
    if m_hm:
        hh, mm = int(m_hm.group(1)), int(m_hm.group(2))
        dt = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if dt <= now:
            dt += timedelta(days=1)
        return int(dt.timestamp()), ""

    # Full datetime
    for fmt in ("%Y-%m-%d %H:%M", "%d.%m.%Y %H:%M", "%Y-%m-%dT%H:%M"):
        try:
            dt = datetime.strptime(s, fmt).replace(tzinfo=TZ)
            return int(dt.timestamp()), ""
        except ValueError:
            continue

    return None, ""


def compute_next_recurring(recurring: str, from_ts: int) -> int | None:
    if not recurring:
        return None
    if recurring.startswith("every:"):
        sec = int(recurring.split(":")[1])
        return max(int(time.time()) + 60, from_ts + sec)
    if recurring.startswith("daily:") or recurring.startswith("weekdays:"):
        kind, hh_s, mm_s = recurring.split(":")
        dt = datetime.fromtimestamp(from_ts, TZ) + timedelta(days=1)
        dt = dt.replace(hour=int(hh_s), minute=int(mm_s), second=0, microsecond=0)
        if kind == "weekdays":
            while dt.weekday() >= 5:
                dt += timedelta(days=1)
        return int(dt.timestamp())
    return None


def add_reminder(chat_id: int, thread_id: int | None, text: str, when_spec: str) -> str:
    init_db()
    ts, rec = parse_when(when_spec)
    if ts is None:
        return (
            f"Не понял время '{when_spec}'. Примеры: '+20m', '+2h', '08:30', "
            "'2026-12-01 09:00', 'daily 08:15', 'weekdays 08:15', 'every 30m'."
        )
    now_str = datetime.now(TZ).strftime("%Y-%m-%d %H:%M")
    with _conn() as c:
        cur = c.execute(
            "INSERT INTO reminders (chat_id, thread_id, text, when_spec, next_fire_ts, recurring, active, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, 1, ?)",
            (chat_id, thread_id, text.strip(), when_spec.strip(), ts, rec, now_str),
        )
        rid = cur.lastrowid
    dt_str = datetime.fromtimestamp(ts, TZ).strftime("%Y-%m-%d %H:%M")
    rec_note = f" (повтор: {rec})" if rec else ""
    return f"Напоминание #{rid} поставлено на {dt_str} (Минск){rec_note}: «{text.strip()}»"


def list_active_reminders() -> list[dict]:
    init_db()
    with _conn() as c:
        rows = c.execute(
            "SELECT id, text, next_fire_ts, recurring FROM reminders WHERE active=1 ORDER BY next_fire_ts ASC"
        ).fetchall()
    return [dict(r) for r in rows]


def list_reminders() -> str:
    rows = list_active_reminders()
    if not rows:
        return "Активных напоминаний нет."
    lines = ["Активные напоминания:"]
    for r in rows:
        dt_str = datetime.fromtimestamp(r["next_fire_ts"], TZ).strftime("%m-%d %H:%M")
        rec = f" [{r['recurring']}]" if r["recurring"] else ""
        lines.append(f"- #{r['id']} · {dt_str}{rec}: {r['text']}")
    return "\n".join(lines)


def delete_reminder(item_id: int) -> str:
    init_db()
    with _conn() as c:
        cur = c.execute("UPDATE reminders SET active=0 WHERE id=?", (int(item_id),))
        if cur.rowcount == 0:
            return f"Напоминание #{item_id} не найдено."
    return f"Напоминание #{item_id} удалено."


def pop_due_reminders() -> list[dict]:
    init_db()
    now_ts = int(time.time())
    due = []
    with _conn() as c:
        rows = c.execute(
            "SELECT * FROM reminders WHERE active=1 AND next_fire_ts <= ?", (now_ts,)
        ).fetchall()
        for r in rows:
            due.append(dict(r))
            nxt = compute_next_recurring(r["recurring"], r["next_fire_ts"])
            if nxt:
                c.execute("UPDATE reminders SET next_fire_ts=? WHERE id=?", (nxt, r["id"]))
            else:
                c.execute("UPDATE reminders SET active=0 WHERE id=?", (r["id"],))
    return due


def add_watcher(chat_id: int, thread_id: int | None, kind: str, target: str, interval_min: int = 15) -> str:
    init_db()
    k = kind.lower().strip()
    if k not in ("url", "tg_chat", "cmd"):
        return "kind должен быть 'url', 'tg_chat' или 'cmd'."
    mins = max(2, int(interval_min or 15))
    now_str = datetime.now(TZ).strftime("%Y-%m-%d %H:%M")
    with _conn() as c:
        cur = c.execute(
            "INSERT INTO watchers (chat_id, thread_id, kind, target, interval_min, active, created_at) "
            "VALUES (?, ?, ?, ?, ?, 1, ?)",
            (chat_id, thread_id, k, target.strip(), mins, now_str),
        )
        wid = cur.lastrowid
    return f"Трекер #{wid} ({k}: {target.strip()}) запущен, проверка каждые {mins} мин."


def list_active_watchers() -> list[dict]:
    init_db()
    with _conn() as c:
        rows = c.execute("SELECT id, kind, target, interval_min, last_check_ts FROM watchers WHERE active=1 ORDER BY id ASC").fetchall()
    return [dict(r) for r in rows]


def list_watchers() -> str:
    rows = list_active_watchers()
    if not rows:
        return "Активных фоновых трекеров нет."
    lines = ["Активные трекеры:"]
    for r in rows:
        lc = datetime.fromtimestamp(r["last_check_ts"], TZ).strftime("%H:%M") if r["last_check_ts"] else "ещё не проверялся"
        lines.append(f"- #{r['id']} [{r['kind']}] {r['target']} (каждые {r['interval_min']}м, посл: {lc})")
    return "\n".join(lines)


def delete_watcher(item_id: int) -> str:
    init_db()
    with _conn() as c:
        cur = c.execute("UPDATE watchers SET active=0 WHERE id=?", (int(item_id),))
        if cur.rowcount == 0:
            return f"Трекер #{item_id} не найден."
    return f"Трекер #{item_id} остановлен."


def get_due_watchers() -> list[dict]:
    init_db()
    now_ts = int(time.time())
    with _conn() as c:
        rows = c.execute(
            "SELECT * FROM watchers WHERE active=1 AND (last_check_ts + interval_min * 60) <= ?",
            (now_ts,),
        ).fetchall()
    return [dict(r) for r in rows]


def update_watcher_state(wid: int, new_hash: str, preview: str) -> None:
    now_ts = int(time.time())
    with _conn() as c:
        c.execute(
            "UPDATE watchers SET last_hash=?, last_preview=?, last_check_ts=? WHERE id=?",
            (new_hash, preview[:400], now_ts, wid),
        )


def add_ledger(category: str, text: str, amount: float = 0.0, currency: str = "BYN") -> str:
    init_db()
    cat = category.lower().strip() or "note"
    now_str = datetime.now(TZ).strftime("%Y-%m-%d %H:%M")
    with _conn() as c:
        cur = c.execute(
            "INSERT INTO ledger (category, amount, currency, text, created_at) VALUES (?, ?, ?, ?, ?)",
            (cat, float(amount or 0.0), currency.upper().strip() or "BYN", text.strip(), now_str),
        )
        lid = cur.lastrowid
    amt_str = f" ({amount} {currency.upper()})" if amount else ""
    return f"Записано в базу #{lid} [{cat}]{amt_str}: {text.strip()}"


def query_ledger(category: str = "", search: str = "", limit: int = 30) -> str:
    init_db()
    sql = "SELECT id, category, amount, currency, text, created_at FROM ledger WHERE 1=1"
    params: list = []
    if category.strip():
        sql += " AND category=?"
        params.append(category.lower().strip())
    if search.strip():
        sql += " AND text LIKE ?"
        params.append(f"%{search.strip()}%")
    sql += " ORDER BY id DESC LIMIT ?"
    params.append(min(100, max(1, int(limit))))

    with _conn() as c:
        rows = c.execute(sql, params).fetchall()

    if not rows:
        return "Записей в базе пока нет."

    totals: dict[str, float] = {}
    lines = ["Записи в личной базе:"]
    for r in rows:
        amt = f" — {r['amount']} {r['currency']}" if r["amount"] else ""
        if r["amount"]:
            totals[r["currency"]] = totals.get(r["currency"], 0.0) + float(r["amount"])
        lines.append(f"- #{r['id']} [{r['category']} · {r['created_at']}]{amt}: {r['text']}")
    if totals:
        sum_s = ", ".join(f"{round(v, 2)} {k}" for k, v in totals.items())
        lines.append(f"\nИтого по выборке: {sum_s}")
    return "\n".join(lines)
