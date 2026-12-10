"""
Agent tools and Gemini function declarations for tonka_agent.
"""

import os
import re
import sys
import uuid
import json
import html
import fcntl
import shlex
import base64
import asyncio
import tempfile
import subprocess
import httpx
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from telethon import TelegramClient, functions
import gsuite
import storage

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATION_DIR = os.path.join(BASE_DIR, "station")
if STATION_DIR not in sys.path:
    sys.path.insert(0, STATION_DIR)
import guard as station_guard
import approval as station_approval

MEMORY_FILE = os.path.join(BASE_DIR, "memory.md")
PENDING_FILE = os.path.join(BASE_DIR, "pending_sends.json")
APPROVAL_STORE = station_approval.ApprovalStore(os.path.join(BASE_DIR, "pending_actions.json"))
STATION_URL = os.environ.get("STATION_URL", "http://127.0.0.1:8787").rstrip("/")
STATION_AUTH_TOKEN = os.environ.get("STATION_AUTH_TOKEN", "").strip()
WATCHER_STATE = os.environ.get("WATCHER_STATE", os.path.join(BASE_DIR, "watcher_state.json"))
WATCHER_SCRIPT = os.environ.get("WATCHER_SCRIPT", os.path.join(BASE_DIR, "watcher.py"))
WATCHER_LOCK = "/tmp/intern_watcher.lock"
VENV_PYTHON = os.environ.get("VENV_PYTHON", sys.executable)


def _gemini_transport() -> httpx.AsyncHTTPTransport:
    """Return IPv4 transport optionally routed via GEMINI_PROXY."""
    proxy = os.environ.get("GEMINI_PROXY", "").strip() or None
    return httpx.AsyncHTTPTransport(local_address="0.0.0.0", proxy=proxy)
MAC_SSH_HOST = os.environ.get("MAC_SSH_HOST", "").strip()
SHELL_BIN = "/bin/zsh" if os.path.exists("/bin/zsh") else "/bin/bash"

TG_API_ID = int(os.environ.get("TG_API_ID", "0"))
TG_API_HASH = os.environ.get("TG_API_HASH", "")
TG_SESSION = os.environ.get("TG_SESSION", os.path.join(BASE_DIR, "tg_session"))

ALIASES = {
    "трэвис": "travis", "тревис": "travis", "скотт": "scott", "скот": "scott",
    "дрейк": "drake", "фладд": "fludd", "флад": "fludd", "сквоз": "sqwoz",
    "карти": "carti", "уикенд": "weeknd", "викенд": "weeknd", "кендрик": "kendrick",
    "ламар": "lamar", "тейлор": "taylor", "свифт": "swift", "айлиш": "eilish",
    "билли": "billie", "лану": "lana", "лана": "lana", "дель": "del", "рей": "rey",
    "салуки": "saluki", "окси": "oxxxymiron", "оксимирон": "oxxxymiron",
    "хаски": "хаски", "скриптонит": "скриптонит", "нойз": "noize mc",
    "арктик": "arctic", "обезьяны": "monkeys", "макар": "macan", "тове": "tove",
}


def _truncate(text: str, limit: int = 4500) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n\n... [обрезано, всего {len(text)} символов]"


def run_bash(command: str) -> str:
    """Execute a shell command on the current host and return stdout/stderr."""
    dec = station_guard.check_command(command)
    if not dec.allowed:
        return f"BLOCKED [{dec.rule}]: {dec.reason}"
    try:
        res = subprocess.run(
            command,
            shell=True,
            capture_output=True,
            text=True,
            timeout=35,
            executable=SHELL_BIN,
        )
        out = station_guard.redact_secrets(res.stdout.strip())
        err = station_guard.redact_secrets(res.stderr.strip())
        if err and not out:
            return _truncate(f"Error (exit {res.returncode}):\n{err}")
        if err and out:
            return _truncate(f"{out}\n\n[stderr]: {err}")
        return _truncate(out) if out else "(команда выполнена, вывод пуст)"
    except subprocess.TimeoutExpired:
        return "Ошибка: таймаут команды (35 сек)."
    except Exception as e:
        return f"Ошибка выполнения: {e}"


def run_mac(command: str) -> str:
    """Run a command on macOS (locally on macOS or via Tailscale SSH from Linux)."""
    dec = station_guard.check_command(command)
    if not dec.allowed:
        return f"BLOCKED [{dec.rule}]: {dec.reason}"
    if sys.platform == "darwin" and not MAC_SSH_HOST:
        return run_bash(command)
    if not MAC_SSH_HOST:
        return "MacBook не привязан (MAC_SSH_HOST не задан в .env)."
    try:
        res = subprocess.run(
            ["ssh", "-o", "ConnectTimeout=4", "-o", "BatchMode=yes", MAC_SSH_HOST, command],
            capture_output=True,
            text=True,
            timeout=25,
        )
        if res.returncode == 255:
            return "MacBook сейчас спит или не в сети (Tailscale/SSH недоступен)."
        out = station_guard.redact_secrets(res.stdout.strip() or res.stderr.strip())
        return _truncate(out) if out else "(выполнено на MacBook)"
    except subprocess.TimeoutExpired:
        return "MacBook не ответил по SSH (таймаут)."
    except Exception as e:
        return f"Ошибка SSH к MacBook: {e}"


def _extract_doc_file(expanded: str) -> str:
    """Extract readable text from .pdf or .docx files."""
    low = expanded.lower()
    if low.endswith(".pdf"):
        try:
            from pypdf import PdfReader
            reader = PdfReader(expanded)
            pages = [f"[Стр. {i+1}]\n{(p.extract_text() or '').strip()}" for i, p in enumerate(reader.pages)]
            return _truncate(f"PDF {expanded} ({len(reader.pages)} стр.):\n\n" + "\n\n".join(pages), 5500)
        except Exception as e:
            return f"Ошибка чтения PDF: {e}"
    if low.endswith(".docx"):
        try:
            import docx
            doc = docx.Document(expanded)
            paras = [p.text for p in doc.paragraphs if p.text.strip()]
            for tbl in doc.tables:
                for row in tbl.rows:
                    paras.append(" | ".join(c.text.strip() for c in row.cells))
            return _truncate(f"DOCX {expanded}:\n\n" + "\n".join(paras), 5500)
        except Exception as e:
            return f"Ошибка чтения DOCX: {e}"
    return ""


def read_file(path: str, start_line: int = 1, end_line: int = 200) -> str:
    """Read lines from a local text file, directory, .pdf, or .docx."""
    dec = station_guard.check_path(path)
    if not dec.allowed:
        return f"BLOCKED [{dec.rule}]: {dec.reason}"
    expanded = os.path.expanduser(path)
    if not os.path.exists(expanded):
        return f"Файл не найден: {expanded}"
    if os.path.isdir(expanded):
        items = sorted(os.listdir(expanded))[:100]
        return f"Это директория. Содержимое ({len(items)}):\n" + "\n".join(items)
    if expanded.lower().endswith((".pdf", ".docx")):
        return _extract_doc_file(expanded)
    try:
        with open(expanded, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
        s = max(0, int(start_line) - 1)
        e = min(len(lines), int(end_line))
        numbered = [f"{idx+1}: {line}" for idx, line in enumerate(lines[s:e], start=s)]
        return _truncate(
            station_guard.redact_secrets(
                f"Файл {expanded} (строки {s+1}-{e} из {len(lines)}):\n" + "".join(numbered)
            )
        )
    except Exception as e:
        return f"Ошибка чтения: {e}"


def write_file(path: str, content: str, append: bool = False) -> str:
    """Write or append text to a local file."""
    dec = station_guard.check_path(path)
    if not dec.allowed:
        return f"BLOCKED [{dec.rule}]: {dec.reason}"
    sec = station_guard.check_secret_text(content)
    if not sec.allowed:
        return f"BLOCKED [{sec.rule}]: {sec.reason}"
    expanded = os.path.expanduser(path)
    try:
        os.makedirs(os.path.dirname(os.path.abspath(expanded)), exist_ok=True)
        mode = "a" if append else "w"
        with open(expanded, mode, encoding="utf-8") as f:
            f.write(content)
        return f"Успешно {'дописано в' if append else 'записано в'} {expanded} ({len(content)} символов)."
    except Exception as e:
        return f"Ошибка записи: {e}"


def save_memory(fact: str) -> str:
    """Append a durable fact or preference about Vanya to memory.md."""
    fact_clean = fact.strip()
    if not fact_clean:
        return "Пустой факт, не сохранено."
    stamp = datetime.now().strftime("%Y-%m-%d")
    entry = f"\n- [{stamp}] {fact_clean}"
    try:
        with open(MEMORY_FILE, "a", encoding="utf-8") as f:
            f.write(entry)
        return f"Запомнил в memory.md: {fact_clean}"
    except Exception as e:
        return f"Ошибка сохранения памяти: {e}"


def _normalize_music_query(q: str) -> list[str]:
    words = q.lower().split()
    variants = [q.strip()]
    translated = [ALIASES.get(w, w) for w in words]
    if translated != words:
        variants.append(" ".join(translated))
    for w in translated:
        if len(w) > 3 and w not in variants:
            variants.append(w)
    return variants


def _run_osascript(scpt: str) -> str:
    return run_mac(f"osascript -e {shlex.quote(scpt)}")


def apple_music(action: str, query: str = "") -> str:
    """Control Apple Music on Vanya's MacBook (locally or via Tailscale SSH)."""
    act = action.lower().strip()
    if act in ("now_playing", "np"):
        scpt = '''
        tell application "Music"
            if it is running then
                try
                    return (name of current track) & " — " & (artist of current track) & " [" & (player state as string) & "]"
                on error
                    return "Музыка открыта, но ничего не играет (" & (player state as string) & ")"
                end try
            else
                return "Приложение Музыка закрыто"
            end if
        end tell
        '''
        return _run_osascript(scpt)
    if act in ("play", "resume"):
        return _run_osascript('tell application "Music" to play')
    if act == "pause":
        return _run_osascript('tell application "Music" to pause')
    if act in ("next", "skip"):
        _run_osascript('tell application "Music" to next track')
        return apple_music("now_playing")
    if act in ("prev", "previous", "back"):
        _run_osascript('tell application "Music" to previous track')
        return apple_music("now_playing")

    if not query.strip():
        return "Нужен параметр query для поиска или запуска."

    variants = _normalize_music_query(query)
    if act == "search":
        for cand in variants:
            clean_q = cand.replace('"', "").replace("'", "").strip()
            scpt = f'''
            tell application "Music"
                set matching to (every track whose artist contains "{clean_q}" or name contains "{clean_q}")
                set outList to {{}}
                repeat with t in matching
                    set end of outList to ((name of t) & " — " & (artist of t))
                    if (count of outList) >= 10 then exit repeat
                end repeat
                return outList
            end tell
            '''
            res = _run_osascript(scpt)
            if "спит или не в сети" in res or "не привязан" in res:
                return res
            if res and not res.startswith(("Error", "Ошибка", "(команда выполнена")):
                return f"Найдено по '{clean_q}':\n{res}"
        return f"В медиатеке ничего не найдено по '{query}'."

    for cand in variants:
        clean_q = cand.replace('"', "").replace("'", "").strip()
        scpt = f'''
        tell application "Music"
            launch
            set matching to (every track whose artist contains "{clean_q}" or name contains "{clean_q}")
            if (count of matching) > 0 then
                set plName to "Плейлист " & "{clean_q}"
                try
                    delete user playlist plName
                end try
                set newPl to (make new user playlist with properties {{name:plName}})
                repeat with t in matching
                    duplicate t to newPl
                end repeat
                play newPl
                set curTrack to (name of current track & " — " & artist of current track)
                return "Запустил плейлист «" & plName & "» (" & ((count of matching) as string) & " треков). Сейчас играет: " & curTrack
            end if
        end tell
        '''
        res = _run_osascript(scpt)
        if "спит или не в сети" in res or "не привязан" in res:
            return res
        if res and "Запустил плейлист" in res:
            return res
    return f"В медиатеке не найдено треков по запросу: {query}"


async def web_search(query: str) -> str:
    """Search the web via Bing RSS (with DuckDuckGo fallback) and return top snippets."""
    headers = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/126.0.0.0 Safari/537.36"}
    try:
        async with httpx.AsyncClient(
            transport=httpx.AsyncHTTPTransport(local_address="0.0.0.0"), timeout=12.0, follow_redirects=True
        ) as client:
            r = await client.get("https://www.bing.com/search", params={"q": query, "format": "rss"}, headers=headers)
            if r.status_code == 200 and "<item>" in r.text:
                root = ET.fromstring(r.text)
                items = root.findall("./channel/item")
                if items:
                    lines = [
                        f"- {(it.findtext('title') or '').strip()}\n  {(it.findtext('description') or '').strip()}\n  ({(it.findtext('link') or '').strip()})"
                        for it in items[:6]
                    ]
                    return _truncate("\n".join(lines))

            r2 = await client.post("https://html.duckduckgo.com/html/", data={"q": query}, headers=headers)
            if r2.status_code != 200:
                return f"Ошибка поиска (HTTP {r2.status_code})"
            matches = re.findall(
                r'class="result__a"[^>]*href="([^"]+)"[^>]*>(.*?)</a>.*?class="result__snippet"[^>]*>(.*?)</a>',
                r2.text,
                re.S,
            )
            if not matches:
                return "Ничего не найдено."
            lines = []
            for href, title, snip in matches[:6]:
                t_clean = html.unescape(re.sub(r"<[^>]+>", "", title)).strip()
                s_clean = html.unescape(re.sub(r"<[^>]+>", "", snip)).strip()
                lines.append(f"- {t_clean}\n  {s_clean}\n  ({href})")
            return _truncate("\n".join(lines))
    except Exception as e:
        return f"Ошибка поиска: {e}"


async def fetch_url(url_or_doc_id: str) -> str:
    """Fetch plain text from a URL, Google Doc, or public Google Sheet."""
    target = url_or_doc_id.strip()
    doc_match = re.search(r"docs\.google\.com/document/d/([a-zA-Z0-9_-]+)", target)
    sheet_match = re.search(r"docs\.google\.com/spreadsheets/d/([a-zA-Z0-9_-]+)", target)
    if doc_match:
        target = f"https://docs.google.com/document/d/{doc_match.group(1)}/export?format=txt"
    elif sheet_match:
        gid_m = re.search(r"[#&?]gid=(\d+)", target)
        gid_q = f"&gid={gid_m.group(1)}" if gid_m else ""
        target = f"https://docs.google.com/spreadsheets/d/{sheet_match.group(1)}/export?format=csv{gid_q}"
    elif re.fullmatch(r"[a-zA-Z0-9_-]{25,}", target):
        target = f"https://docs.google.com/document/d/{target}/export?format=txt"

    try:
        async with httpx.AsyncClient(
            transport=httpx.AsyncHTTPTransport(local_address="0.0.0.0"), timeout=15.0, follow_redirects=True
        ) as client:
            r = await client.get(target, headers={"User-Agent": "Mozilla/5.0"})
            if r.status_code != 200:
                return f"Ошибка загрузки (HTTP {r.status_code})"
            if "accounts.google.com" in str(r.url):
                return "Документ закрыт (требует авторизацию Google)."
            txt = r.text.lstrip("\ufeff")
            if "<html" in txt[:500].lower():
                txt = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", txt, flags=re.S | re.I)
                txt = html.unescape(re.sub(r"<[^>]+>", " ", txt))
                txt = re.sub(r"[ \t]+", " ", txt)
                txt = re.sub(r"\n{3,}", "\n\n", txt)
            return _truncate(txt.strip(), 5000)
    except Exception as e:
        return f"Ошибка загрузки: {e}"


async def _fetch_doc_wc(client: httpx.AsyncClient, doc_id: str) -> int | None:
    try:
        r = await client.get(
            f"https://docs.google.com/document/d/{doc_id}/export?format=txt",
            headers={"User-Agent": "Mozilla/5.0"},
        )
        if r.status_code == 200 and "accounts.google.com" not in str(r.url):
            txt = r.text.lstrip("\ufeff").strip()
            return len(txt.split()) if txt else 0
    except Exception:
        pass
    return None


async def interns_status(refresh_docs: bool = True) -> str:
    """Get status of all 6 intern teams & Google Docs (fetches live doc word counts fast)."""
    parts = []
    if not os.path.exists(WATCHER_STATE):
        return "Файл состояния вотчера не найден."

    try:
        with open(WATCHER_STATE, "r", encoding="utf-8") as f:
            st = json.load(f)
    except Exception as e:
        return f"Ошибка чтения state: {e}"

    counts = dict(st.get("doc_word_counts", {}))
    docs = st.get("team_docs", {})
    watched = st.get("watched_chats", {})

    if refresh_docs and docs:
        async with httpx.AsyncClient(timeout=10.0, follow_redirects=True) as client:
            tasks = {team: _fetch_doc_wc(client, did) for team, did in docs.items()}
            results = await asyncio.gather(*tasks.values())
            for team, wc in zip(tasks.keys(), results):
                if wc is not None:
                    counts[docs[team]] = wc

    parts.append("Курируемые чаты:")
    for cid, info in watched.items():
        parts.append(f"- Команда {info.get('team')}: {info.get('title')} (id={cid}, last_msg={info.get('last_msg_id')})")
    parts.append("\nДоки Task 2 (слов сейчас):")
    for team in sorted(docs.keys()):
        did = docs[team]
        wc = counts.get(did, "?")
        parts.append(f"- Команда {team}: {wc} слов — https://docs.google.com/document/d/{did}/edit")
    return "\n".join(parts)


def _extract_plain_text(m) -> str:
    """Extract normal text and rich_message block text from a Telethon message."""
    chunks = []
    if m.message:
        chunks.append(m.message)
    if hasattr(m, "rich_message") and m.rich_message and hasattr(m.rich_message, "blocks"):
        def _plain(obj):
            if obj is None:
                return ""
            if isinstance(obj, str):
                return obj
            if hasattr(obj, "text"):
                return _plain(obj.text)
            if hasattr(obj, "texts"):
                return "".join(_plain(x) for x in obj.texts)
            return ""
        for b in m.rich_message.blocks:
            t = getattr(b, "text", None)
            if t:
                p = _plain(t).strip()
                if p:
                    chunks.append(p)
    return "\n".join(chunks).strip()


async def _run_with_tg_lock(fn):
    """Acquire the shared Telethon session lock with retry to prevent SQLite lock contention."""
    lock_fd = open(WATCHER_LOCK, "w")
    acquired = False
    for _ in range(25):
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            acquired = True
            break
        except BlockingIOError:
            await asyncio.sleep(0.5)
    if not acquired:
        lock_fd.close()
        return "Telegram сессия сейчас занята фоновым вотчером, попробуй через пару секунд."

    client = TelegramClient(TG_SESSION, TG_API_ID, TG_API_HASH)
    try:
        await client.connect()
        if not await client.is_user_authorized():
            return "Telegram сессия не авторизована."
        return await fn(client)
    except Exception as e:
        return f"Ошибка Telegram: {e}"
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        except Exception:
            pass
        lock_fd.close()


async def _find_tg_entity(client, chat_name_or_id: str):
    """Resolve chat, channel, or contact by ID, @username, dialog title, or contact name."""
    raw = chat_name_or_id.strip()
    if raw.startswith("@") or re.fullmatch(r"-?\d+", raw):
        try:
            ent_id = int(raw) if re.fullmatch(r"-?\d+", raw) else raw
            return await client.get_entity(ent_id)
        except Exception:
            pass

    q = raw.lower()
    dialogs = await client.get_dialogs(limit=200)
    for d in dialogs:
        if q in (d.name or "").lower():
            return d.entity

    try:
        contacts = await client(functions.contacts.GetContactsRequest(hash=0))
        for u in getattr(contacts, "users", []):
            full = f"{getattr(u, 'first_name', '') or ''} {getattr(u, 'last_name', '') or ''}".strip().lower()
            if q in full or (getattr(u, "username", None) and q in u.username.lower()):
                return u
    except Exception:
        pass
    return None


def _parse_schedule_time(schedule_time: str) -> datetime | None:
    """Parse 'HH:MM' or 'YYYY-MM-DD HH:MM' in Europe/Minsk timezone."""
    s = schedule_time.strip()
    if not s:
        return None
    tz = ZoneInfo("Europe/Minsk")
    now = datetime.now(tz)
    m_hm = re.fullmatch(r"(\d{1,2}):(\d{2})", s)
    if m_hm:
        hh, mm = int(m_hm.group(1)), int(m_hm.group(2))
        dt = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if dt <= now:
            dt += timedelta(days=1)
        return dt
    for fmt in ("%Y-%m-%d %H:%M", "%d.%m.%Y %H:%M", "%Y-%m-%dT%H:%M"):
        try:
            return datetime.strptime(s, fmt).replace(tzinfo=tz)
        except ValueError:
            continue
    return None


async def telegram_chats(filter_query: str = "") -> str:
    """List Telegram dialogs and contacts matching filter_query."""
    async def _op(client):
        dialogs = await client.get_dialogs(limit=150)
        q = filter_query.lower().strip()
        lines = []
        seen_ids = set()
        for d in dialogs:
            title = d.name or ""
            uname = getattr(d.entity, "username", None)
            if q and q not in title.lower() and (not uname or q not in uname.lower()):
                continue
            seen_ids.add(d.id)
            tag = f"@{uname}" if uname else f"id={d.id}"
            unread = f" [непроч: {d.unread_count}]" if d.unread_count else ""
            lines.append(f"- {title} ({tag}){unread}")
        if q:
            try:
                contacts = await client(functions.contacts.GetContactsRequest(hash=0))
                for u in getattr(contacts, "users", []):
                    if u.id in seen_ids:
                        continue
                    full = f"{getattr(u, 'first_name', '') or ''} {getattr(u, 'last_name', '') or ''}".strip()
                    uname = getattr(u, "username", None)
                    if q in full.lower() or (uname and q in uname.lower()):
                        tag = f"@{uname}" if uname else f"id={u.id}"
                        lines.append(f"- {full} ({tag}) [контакт]")
            except Exception:
                pass
        return _truncate("\n".join(lines[:40])) if lines else f"Чаты и контакты по запросу '{filter_query}' не найдены."

    return await _run_with_tg_lock(_op)


async def telegram_read(chat_name_or_id: str, limit: int = 15) -> str:
    """Read last N messages from a Telegram chat, group, channel, or contact."""
    async def _op(client):
        target = await _find_tg_entity(client, chat_name_or_id)
        if target is None:
            return f"Не найден чат или контакт '{chat_name_or_id}'."

        lim = min(max(1, int(limit)), 30)
        msgs = await client.get_messages(target, limit=lim)
        title = getattr(target, "title", None) or f"{getattr(target, 'first_name', '') or ''} {getattr(target, 'last_name', '') or ''}".strip() or chat_name_or_id
        out = [f"Последние {len(msgs)} сообщений из «{title}»:"]
        for m in reversed(msgs):
            sender = await m.get_sender()
            sname = getattr(sender, "first_name", None) or getattr(sender, "title", None) or "Unknown"
            tstr = m.date.strftime("%m-%d %H:%M")
            body = _extract_plain_text(m) or "[медиа без текста]"
            out.append(f"[{tstr}] {sname}: {body[:400]}")
        return _truncate("\n".join(out))

    return await _run_with_tg_lock(_op)


def _load_pending() -> dict:
    if os.path.exists(PENDING_FILE):
        try:
            with open(PENDING_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {}


def _save_pending(data: dict) -> None:
    tmp = PENDING_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, PENDING_FILE)


async def synthesize_voice_ogg(text: str) -> bytes | None:
    """Synthesize speech using Gemini 3.8 Flash TTS and transcode WAV -> OGG Opus via ffmpeg."""
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        return None
    url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-3.8-flash-tts:generateContent?key={api_key}"
    payload = {
        "contents": [{"parts": [{"text": text[:1500]}]}],
        "generationConfig": {
            "responseModalities": ["AUDIO"],
            "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": "Kore"}}},
        },
    }
    try:
        async with httpx.AsyncClient(
            transport=httpx.AsyncHTTPTransport(local_address="0.0.0.0"), timeout=30.0
        ) as client:
            r = await client.post(url, json=payload)
            if r.status_code != 200:
                return None
            parts = r.json()["candidates"][0]["content"]["parts"]
            b64_data = next((p["inlineData"]["data"] for p in parts if "inlineData" in p), None)
            if not b64_data:
                return None
            wav_bytes = base64.b64decode(b64_data)
    except Exception:
        return None

    with tempfile.TemporaryDirectory() as td:
        wav_p = os.path.join(td, "in.wav")
        ogg_p = os.path.join(td, "out.ogg")
        with open(wav_p, "wb") as f:
            f.write(wav_bytes)
        res = subprocess.run(
            ["ffmpeg", "-y", "-i", wav_p, "-c:a", "libopus", "-b:a", "48k", ogg_p],
            capture_output=True,
        )
        if res.returncode == 0 and os.path.exists(ogg_p):
            with open(ogg_p, "rb") as f:
                return f.read()
    return None


async def speak_voice(text: str, context: dict | None = None) -> str:
    """Generate a TTS voice message and send it to Vanya in the current bot chat/thread."""
    ctx = context or {}
    bot_token = ctx.get("bot_token") or os.environ.get("TELEGRAM_BOT_TOKEN", "")
    chat_id = ctx.get("chat_id")
    thread_id = ctx.get("thread_id")
    if not bot_token or not chat_id:
        return "Не задан чат для отправки голосового."

    ogg = await synthesize_voice_ogg(text)
    if not ogg:
        return "Не удалось озвучить текст (проверь VPN для Gemini TTS или наличие ffmpeg)."

    try:
        async with httpx.AsyncClient(
            transport=httpx.AsyncHTTPTransport(local_address="0.0.0.0"), timeout=25.0
        ) as client:
            data = {"chat_id": str(chat_id)}
            if thread_id:
                data["message_thread_id"] = str(thread_id)
            r = await client.post(
                f"https://api.telegram.org/bot{bot_token}/sendVoice",
                data=data,
                files={"voice": ("voice.ogg", ogg, "audio/ogg")},
            )
            if r.status_code == 200 and r.json().get("ok"):
                return "Голосовое сообщение отправлено."
            return f"Ошибка отправки voice: {r.text[:200]}"
    except Exception as e:
        return f"Ошибка отправки голосового: {e}"


async def _do_telethon_send(
    target_query: str, message_text: str, schedule_iso: str = "", send_as_voice: bool = False
) -> str:
    sched_dt = datetime.fromisoformat(schedule_iso) if schedule_iso else None
    ogg_bytes = await synthesize_voice_ogg(message_text) if send_as_voice else None
    if send_as_voice and not ogg_bytes:
        return "Не удалось сгенерировать голосовое через TTS; отправка отменена."

    async def _op(client):
        target = await _find_tg_entity(client, target_query)
        if target is None:
            return f"Не найден чат или контакт '{target_query}'."
        title = getattr(target, "title", None) or f"{getattr(target, 'first_name', '') or ''} {getattr(target, 'last_name', '') or ''}".strip() or target_query

        if sched_dt and not send_as_voice:
            try:
                existing = await client(functions.messages.GetScheduledHistoryRequest(peer=target, hash=0))
                target_utc_ts = int(sched_dt.timestamp())
                for m in getattr(existing, "messages", []):
                    if (m.message or "") == message_text and abs(int(m.date.timestamp()) - target_utc_ts) <= 60:
                        return f"Уже запланировано для «{title}» на {sched_dt.strftime('%Y-%m-%d %H:%M')} (Минск): «{message_text}»"
            except Exception:
                pass

        if send_as_voice and ogg_bytes:
            with tempfile.NamedTemporaryFile(suffix=".ogg", delete=False) as tf:
                tf.write(ogg_bytes)
                tmp_path = tf.name
            try:
                await client.send_file(target, tmp_path, voice_note=True, schedule=sched_dt)
            finally:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
            when = f" на {sched_dt.strftime('%Y-%m-%d %H:%M')}" if sched_dt else ""
            return f"Голосовое отправлено для «{title}»{when}: «{message_text}»"

        if sched_dt:
            await client.send_message(target, message_text, schedule=sched_dt)
            return f"Отложенное сообщение для «{title}» запланировано на {sched_dt.strftime('%Y-%m-%d %H:%M')} (Минск): «{message_text}»"
        await client.send_message(target, message_text)
        return f"Отправлено в «{title}»: «{message_text}»"

    return await _run_with_tg_lock(_op)


async def telegram_send(
    chat_name_or_id: str,
    message_text: str,
    schedule_time: str = "",
    send_as_voice: bool = False,
    context: dict | None = None,
) -> str:
    """Resolve recipient and either send directly (for Saved Messages) or prompt Vanya with confirm buttons."""
    sched_dt = None
    if schedule_time.strip():
        sched_dt = _parse_schedule_time(schedule_time)
        if sched_dt is None:
            return f"Не понял формат времени '{schedule_time}'. Используй 'HH:MM' (например '08:30') или 'YYYY-MM-DD HH:MM'."

    async def _resolve(client):
        ent = await _find_tg_entity(client, chat_name_or_id)
        if ent is None:
            return None, None
        tid = getattr(ent, "id", None)
        title = getattr(ent, "title", None) or f"{getattr(ent, 'first_name', '') or ''} {getattr(ent, 'last_name', '') or ''}".strip() or chat_name_or_id
        return tid, title

    resolved = await _run_with_tg_lock(_resolve)
    if isinstance(resolved, str):
        return resolved
    target_id, resolved_title = resolved
    if target_id is None:
        return f"Не найден чат или контакт '{chat_name_or_id}'."

    allowed_uid = int(os.environ.get("ALLOWED_USER_ID", "0"))
    schedule_iso = sched_dt.isoformat() if sched_dt else ""

    # Sending to self (Saved Messages) doesn't need confirmation
    if chat_name_or_id.strip().lower() in ("me", "saved", "избранное") or target_id == allowed_uid:
        return await _do_telethon_send(str(target_id), message_text, schedule_iso, send_as_voice)

    ctx = context or {}
    bot_token = ctx.get("bot_token") or os.environ.get("TELEGRAM_BOT_TOKEN", "")
    chat_id = ctx.get("chat_id")
    thread_id = ctx.get("thread_id")
    if not bot_token or not chat_id:
        return "Нет контекста чата для запроса подтверждения."

    draft_id = uuid.uuid4().hex[:8]
    pending = _load_pending()
    pending[draft_id] = {
        "target_query": str(target_id),
        "title": resolved_title,
        "text": message_text,
        "schedule_iso": schedule_iso,
        "send_as_voice": bool(send_as_voice),
        "origin_chat_id": chat_id,
        "origin_thread_id": thread_id,
    }
    _save_pending(pending)

    kind_lbl = "Голосовое сообщение" if send_as_voice else "Сообщение"
    when_lbl = f"\nВремя (Минск): {sched_dt.strftime('%Y-%m-%d %H:%M')}" if sched_dt else ""
    prompt_txt = (
        f"Подтвердить отправку?\n\n"
        f"Кому: {resolved_title}\n"
        f"Тип: {kind_lbl}{when_lbl}\n"
        f"Текст: «{message_text}»"
    )
    payload: dict = {
        "chat_id": int(chat_id),
        "text": prompt_txt,
        "reply_markup": {
            "inline_keyboard": [[
                {"text": "✅ Отправить", "callback_data": f"send:{draft_id}"},
                {"text": "❌ Отмена", "callback_data": f"cancel:{draft_id}"},
            ]]
        },
    }
    if thread_id:
        payload["message_thread_id"] = int(thread_id)

    async with httpx.AsyncClient(
        transport=httpx.AsyncHTTPTransport(local_address="0.0.0.0"), timeout=15.0
    ) as client:
        r = await client.post(f"https://api.telegram.org/bot{bot_token}/sendMessage", json=payload)
        if r.status_code != 200:
            return f"Ошибка показа кнопок подтверждения: {r.text[:200]}"

    return f"Черновик для «{resolved_title}» создан (id={draft_id}) — жми кнопку ✅ Отправить или ❌ Отмена прямо в чате."


async def execute_pending_send(draft_id: str) -> str:
    pending = _load_pending()
    item = pending.pop(draft_id, None)
    _save_pending(pending)
    if not item:
        return "Черновик уже использован или устарел."
    return await _do_telethon_send(
        item["target_query"],
        item["text"],
        item.get("schedule_iso", ""),
        bool(item.get("send_as_voice", False)),
    )


def cancel_pending_send(draft_id: str) -> str:
    pending = _load_pending()
    item = pending.pop(draft_id, None)
    _save_pending(pending)
    if not item:
        return "Черновик уже удален."
    return f"Отменено: отправка для «{item['title']}» отменена."


PLUGINS_DIR = os.environ.get("PLUGINS_DIR", os.path.expanduser("~/.gemini/config/plugins"))
BUILTIN_SKILLS_DIR = os.environ.get("BUILTIN_SKILLS_DIR", os.path.expanduser("~/.gemini/antigravity/builtin/skills"))


def read_skill(name: str = "") -> str:
    """List installed plugins/skills or read SKILL.md + scripts for a given plugin/skill."""
    q = name.lower().strip()
    if not q or q in ("list", "all"):
        plugins = sorted(os.listdir(PLUGINS_DIR)) if os.path.isdir(PLUGINS_DIR) else []
        builtins = sorted(os.listdir(BUILTIN_SKILLS_DIR)) if os.path.isdir(BUILTIN_SKILLS_DIR) else []
        return "Плагины (~/.gemini/config/plugins):\n" + ", ".join(plugins) + "\n\nВстроенные скиллы:\n" + ", ".join(builtins)

    matches = []
    for base in (PLUGINS_DIR, BUILTIN_SKILLS_DIR):
        if not os.path.isdir(base):
            continue
        for root, _, files in os.walk(base):
            if "SKILL.md" in files:
                rel = os.path.relpath(root, base).lower()
                if q in rel:
                    matches.append(os.path.join(root, "SKILL.md"))

    if not matches:
        return f"Плагин/скилл '{name}' не найден. Вызови read_skill('list') чтобы увидеть список."

    skill_path = sorted(matches, key=len)[0]
    plugin_root = os.path.dirname(skill_path)
    scripts = []
    for root, _, files in os.walk(plugin_root):
        for fn in files:
            if fn.endswith((".py", ".sh", ".js", ".ts")):
                scripts.append(os.path.join(root, fn))

    try:
        with open(skill_path, "r", encoding="utf-8", errors="replace") as f:
            txt = f.read()
        info = f"SKILL: {skill_path}\n"
        if scripts:
            info += "Скрипты:\n" + "\n".join(f"- {s}" for s in scripts[:10]) + "\n\n"
        return _truncate(info + txt, 5000)
    except Exception as e:
        return f"Ошибка чтения {skill_path}: {e}"


def apple_music_uncensor(query: str) -> str:
    """Download and import explicit/uncensored track with iTunes artwork into Apple Music."""
    script = os.path.join(PLUGINS_DIR, "apple-music-uncensor/scripts/import_uncensored.py")
    if not os.path.exists(script):
        return f"Скрипт не найден: {script}"
    safe_q = query.replace('"', "").replace("'", "").strip()
    return run_bash(f'python3 "{script}" "{safe_q}"')


def last30days_search(topic: str) -> str:
    """Run last30days plugin script to research Reddit/X/HN/YouTube/GitHub trends."""
    script = os.path.join(PLUGINS_DIR, "last30days/skills/last30days/scripts/last30days.py")
    if not os.path.exists(script):
        return f"Скрипт не найден: {script}"
    safe_t = topic.replace('"', "").replace("'", "").strip()
    return run_bash(f'python3 "{script}" "{safe_t}"')


async def context7_docs(library_name: str, query: str) -> str:
    """Query Context7 public MCP server for up-to-date library/framework docs."""
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    url = "https://mcp.context7.com/mcp"
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            r1 = await client.post(
                url,
                headers=headers,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "resolve-library-id", "arguments": {"libraryName": library_name, "query": query}},
                },
            )
            txt1 = r1.text
            m_id = re.search(r"(/[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+)", txt1)
            if not m_id:
                return _truncate(f"Не удалось найти libraryId для '{library_name}'. Ответ:\n{txt1}", 2000)
            lib_id = m_id.group(1)
            r2 = await client.post(
                url,
                headers=headers,
                json={
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "query-docs", "arguments": {"libraryId": lib_id, "query": query}},
                },
            )
            return _truncate(f"[Context7: {lib_id}]\n{r2.text}", 4500)
    except Exception as e:
        return f"Ошибка Context7: {e}"


async def create_topic(name: str, context: dict | None = None) -> str:
    """Create a new Telegram Forum Topic (task thread) via Bot API."""
    ctx = context or {}
    bot_token = ctx.get("bot_token") or os.environ.get("TELEGRAM_BOT_TOKEN", "")
    target_chat = ctx.get("forum_chat_id") or ctx.get("chat_id")
    if not bot_token or not target_chat:
        return "Не задан форум-чат для создания темы."
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            r = await client.post(
                f"https://api.telegram.org/bot{bot_token}/createForumTopic",
                json={"chat_id": int(target_chat), "name": name.strip()[:120]},
            )
            data = r.json()
            if not data.get("ok"):
                return f"Не удалось создать тему: {data.get('description', r.text)}"
            tid = data["result"]["message_thread_id"]
            cid_str = str(target_chat)
            link = ""
            if cid_str.startswith("-100"):
                link = f" · https://t.me/c/{cid_str[4:]}/{tid}"
            await client.post(
                f"https://api.telegram.org/bot{bot_token}/sendMessage",
                json={
                    "chat_id": int(target_chat),
                    "message_thread_id": tid,
                    "text": f"Создана ветка для таски: {name.strip()}. Пиши сюда — контекст этой темы изолирован от остальных.",
                },
            )
            return f"Создана новая ветка-форма «{name.strip()}» (thread_id={tid}{link})"
    except Exception as e:
        return f"Ошибка создания темы: {e}"


async def _gemini_inline_analyze(raw_bytes: bytes, mime_type: str, prompt: str) -> str:
    """Analyze image, audio, or short video bytes with Gemini multimodal API."""
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        return "Нет GEMINI_API_KEY для анализа медиа."
    payload = {
        "contents": [{
            "role": "user",
            "parts": [
                {"inlineData": {"mimeType": mime_type, "data": base64.b64encode(raw_bytes).decode("ascii")}},
                {"text": prompt},
            ],
        }]
    }
    async with httpx.AsyncClient(
        transport=_gemini_transport(), timeout=35.0
    ) as client:
        for model in ("gemini-3.5-flash-lite", "gemini-4-hydrogen", "gemini-flash-lite-latest"):
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
            try:
                r = await client.post(url, json=payload)
                if r.status_code == 200:
                    parts = r.json()["candidates"][0]["content"]["parts"]
                    return "\n".join(p["text"] for p in parts if "text" in p).strip()
            except Exception:
                continue
    return "Не удалось проанализировать медиа через Gemini (проверь VPN или лимиты)."


async def _send_tg_bytes(
    bot_token: str, chat_id: int, thread_id: int | None, filename: str, raw_bytes: bytes, caption: str = "", as_photo: bool = False
) -> str:
    method = "sendPhoto" if as_photo else "sendDocument"
    field = "photo" if as_photo else "document"
    data = {"chat_id": str(chat_id)}
    if thread_id:
        data["message_thread_id"] = str(thread_id)
    if caption:
        data["caption"] = caption[:1000]
    async with httpx.AsyncClient(
        transport=httpx.AsyncHTTPTransport(local_address="0.0.0.0"), timeout=45.0
    ) as client:
        r = await client.post(
            f"https://api.telegram.org/bot{bot_token}/{method}",
            data=data,
            files={field: (filename, raw_bytes)},
        )
        if r.status_code == 200 and r.json().get("ok"):
            return f"Файл «{filename}» отправлен в Telegram."
        return f"Ошибка отправки файла: {r.text[:250]}"


async def send_file(path: str, caption: str = "", context: dict | None = None) -> str:
    """Send a local file or image directly to Vanya in the active Telegram chat/thread."""
    ctx = context or {}
    bot_token = ctx.get("bot_token") or os.environ.get("TELEGRAM_BOT_TOKEN", "")
    chat_id = ctx.get("chat_id")
    thread_id = ctx.get("thread_id")
    if not bot_token or not chat_id:
        return "Нет контекста чата для отправки файла."
    expanded = os.path.expanduser(path)
    if not os.path.exists(expanded) or os.path.isdir(expanded):
        return f"Файл не найден: {expanded}"
    size = os.path.getsize(expanded)
    if size > 48 * 1024 * 1024:
        return f"Файл слишком большой для Telegram Bot API ({size // (1024*1024)} MB > 50 MB)."
    with open(expanded, "rb") as f:
        raw = f.read()
    fname = os.path.basename(expanded)
    is_photo = fname.lower().endswith((".png", ".jpg", ".jpeg", ".webp")) and size < 9 * 1024 * 1024
    return await _send_tg_bytes(bot_token, int(chat_id), thread_id, fname, raw, caption=caption, as_photo=is_photo)


async def mac_peek(mode: str, query: str = "", context: dict | None = None) -> str:
    """Inspect MacBook clipboard, screen screenshot, or Apple Notes (locally or via SSH)."""
    m = mode.lower().strip()
    if m == "clipboard":
        return await asyncio.to_thread(run_mac, "pbpaste")

    if m == "notes_list":
        scpt = '''
        tell application "Notes"
            set out to {}
            set lim to 20
            if (count of notes) < lim then set lim to (count of notes)
            repeat with i from 1 to lim
                set end of out to (name of note i)
            end repeat
            return out
        end tell
        '''
        return await asyncio.to_thread(_run_osascript, scpt)

    if m in ("notes_read", "notes_search"):
        q = query.replace('"', "").replace("'", "").strip()
        scpt = f'''
        tell application "Notes"
            set out to ""
            set hits to (every note whose name contains "{q}" or plaintext contains "{q}")
            set c to 0
            repeat with n in hits
                set c to c + 1
                set out to out & "=== " & (name of n) & " ===\n" & (plaintext of n) & "\n\n"
                if c >= 5 then exit repeat
            end repeat
            if out is "" then return "Заметки по запросу не найдены."
            return out
        end tell
        '''
        return _truncate(await asyncio.to_thread(_run_osascript, scpt), 5000)

    if m == "screen":
        tmp_remote = "/tmp/tonka_mac_screen.png"
        cap_res = await asyncio.to_thread(
            run_mac, f"screencapture -x {tmp_remote} && sips -Z 1600 {tmp_remote} >/dev/null && base64 -i {tmp_remote}"
        )
        if "спит или не в сети" in cap_res or "не привязан" in cap_res or cap_res.startswith("Error"):
            return cap_res
        # On local macOS run_mac returns base64 directly or truncated; better read file directly if local!
        if sys.platform == "darwin" and not MAC_SSH_HOST:
            await asyncio.to_thread(run_bash, f"screencapture -x {tmp_remote} && sips -Z 1600 {tmp_remote} >/dev/null")
            if not os.path.exists(tmp_remote):
                return "Не удалось сделать скриншот (проверь разрешение Screen Recording для терминала/python)."
            with open(tmp_remote, "rb") as f:
                img_bytes = f.read()
        else:
            b64_raw = await asyncio.to_thread(
                lambda: subprocess.run(
                    ["ssh", "-o", "ConnectTimeout=4", "-o", "BatchMode=yes", MAC_SSH_HOST, f"screencapture -x {tmp_remote} && sips -Z 1600 {tmp_remote} >/dev/null && base64 {tmp_remote}"],
                    capture_output=True, text=True, timeout=25
                ).stdout
            )
            try:
                img_bytes = base64.b64decode(b64_raw)
            except Exception as e:
                return f"Не удалось получить скриншот с MacBook: {e}"

        ctx = context or {}
        if ctx.get("bot_token") and ctx.get("chat_id"):
            await _send_tg_bytes(
                ctx["bot_token"], int(ctx["chat_id"]), ctx.get("thread_id"), "mac_screen.png", img_bytes, caption="Экран MacBook", as_photo=True
            )
        q_prompt = query.strip() or "Опиши кратко, что сейчас открыто на экране MacBook пользователя; если есть ошибка или текст — разбери."
        analysis = await _gemini_inline_analyze(img_bytes, "image/png", q_prompt)
        return f"Скриншот экрана MacBook отправлен и проанализирован:\n{analysis}"

    return "mode должен быть 'clipboard', 'screen', 'notes_list' или 'notes_read'."


async def telegram_search_all(query: str, limit: int = 15) -> str:
    """Global search across ALL Telegram dialogs, groups, channels, and DMs."""
    async def _op(client):
        lim = min(max(1, int(limit)), 25)
        out = [f"Глобальный поиск по Telegram «{query}»:"]
        count = 0
        async for m in client.iter_messages(None, search=query, limit=lim):
            count += 1
            chat = await m.get_chat()
            sender = await m.get_sender()
            ctitle = getattr(chat, "title", None) or f"{getattr(chat, 'first_name', '') or ''} {getattr(chat, 'last_name', '') or ''}".strip() or str(m.chat_id)
            sname = getattr(sender, "first_name", None) or getattr(sender, "title", None) or "?"
            tstr = m.date.strftime("%m-%d %H:%M")
            body = _extract_plain_text(m).replace("\n", " ")[:250]
            uname = getattr(chat, "username", None)
            link = ""
            if uname:
                link = f" · https://t.me/{uname}/{m.id}"
            elif str(m.chat_id).startswith("-100"):
                link = f" · https://t.me/c/{str(m.chat_id)[4:]}/{m.id}"
            out.append(f"- [{tstr}] {ctitle} ({sname}): {body}{link} (id={m.id})")
        if count == 0:
            return f"По запросу «{query}» ничего не найдено в Telegram."
        return _truncate("\n".join(out))

    return await _run_with_tg_lock(_op)


async def telegram_read_media(chat_name_or_id: str, msg_id: int = 0, question: str = "") -> str:
    """Download and inspect voice note, video note (кружочек), photo, PDF, or DOCX from a Telegram chat."""
    async def _download(client):
        target = await _find_tg_entity(client, chat_name_or_id)
        if target is None:
            return None, f"Не найден чат '{chat_name_or_id}'."
        msg = None
        if msg_id:
            msg = await client.get_messages(target, ids=int(msg_id))
        else:
            msgs = await client.get_messages(target, limit=15)
            for m in msgs:
                if m.media:
                    msg = m
                    break
        if msg is None or not msg.media:
            return None, "В последних сообщениях не найдено медиа/вложений."

        tmp_dir = tempfile.mkdtemp()
        fpath = await client.download_media(msg, file=tmp_dir)
        sender = await msg.get_sender()
        sname = getattr(sender, "first_name", None) or getattr(sender, "title", None) or "?"
        return {"path": fpath, "dir": tmp_dir, "sender": sname, "msg_id": msg.id, "caption": msg.message or "", "voice": bool(msg.voice), "round": bool(msg.video_note), "photo": bool(msg.photo)}, ""

    res = await _run_with_tg_lock(_download)
    if isinstance(res, str):
        return res
    info, err = res
    if err or not info or not info["path"]:
        return err or "Не удалось скачать вложение."

    fpath = info["path"]
    try:
        low = fpath.lower()
        if low.endswith((".pdf", ".docx", ".txt", ".py", ".md", ".json")):
            text_out = read_file(fpath, 1, 250)
            return f"Вложение от {info['sender']} (msg_id={info['msg_id']}):\n{text_out}"

        mime = "application/octet-stream"
        if low.endswith((".jpg", ".jpeg")):
            mime = "image/jpeg"
        elif low.endswith(".png"):
            mime = "image/png"
        elif low.endswith((".oga", ".ogg", ".opus")):
            mime = "audio/ogg"
        elif low.endswith(".mp3"):
            mime = "audio/mpeg"
        elif low.endswith(".mp4"):
            # Extract audio if video_note / video is small, or send video directly if <= 15MB
            if info["round"] or os.path.getsize(fpath) > 12 * 1024 * 1024:
                ogg_p = fpath + ".ogg"
                conv = subprocess.run(["ffmpeg", "-y", "-i", fpath, "-vn", "-c:a", "libopus", "-b:a", "48k", ogg_p], capture_output=True)
                if conv.returncode == 0 and os.path.exists(ogg_p):
                    fpath = ogg_p
                    mime = "audio/ogg"
                else:
                    mime = "video/mp4"
            else:
                mime = "video/mp4"

        if os.path.getsize(fpath) > 18 * 1024 * 1024:
            return f"Медиа слишком большое ({os.path.getsize(fpath) // (1024*1024)} MB) для онлайн-разбора."

        with open(fpath, "rb") as f:
            raw = f.read()
        prompt = question.strip() or (
            "Расшифруй дословно это голосовое/кружочек и выдели суть."
            if mime.startswith("audio")
            else "Опиши содержимое этого изображения/видео и извлеки весь важный текст."
        )
        ans = await _gemini_inline_analyze(raw, mime, prompt)
        return f"Разбор вложения от {info['sender']} (msg_id={info['msg_id']}, подпись: «{info['caption']}»):\n\n{ans}"
    finally:
        subprocess.run(["rm", "-rf", info["dir"]], capture_output=True)


async def analyze_video_url(url: str, question: str = "Сделай подробный конспект видео с ключевыми мыслями и таймкодами") -> str:
    """Summarize or inspect YouTube / video URL using yt-dlp subtitles or audio fallback."""
    with tempfile.TemporaryDirectory() as td:
        # 1. Try instant subtitles (YouTube auto/manual captions)
        sub_cmd = [
            "yt-dlp", "--skip-download", "--write-auto-sub", "--write-sub",
            "--sub-lang", "ru,en", "--sub-format", "vtt", "-o", f"{td}/vid", url.strip()
        ]
        await asyncio.to_thread(lambda: subprocess.run(sub_cmd, capture_output=True, text=True, timeout=30))
        vtt_files = [os.path.join(td, fn) for fn in os.listdir(td) if fn.endswith(".vtt")]
        if vtt_files:
            with open(vtt_files[0], "r", encoding="utf-8", errors="replace") as f:
                raw_vtt = f.read()
            cleaned_lines = []
            seen = set()
            for line in raw_vtt.splitlines():
                line = re.sub(r"<[^>]+>", "", line).strip()
                if not line or line.startswith(("WEBVTT", "Kind:", "Language:")) or "-->" in line:
                    continue
                if line not in seen:
                    seen.add(line)
                    cleaned_lines.append(line)
            transcript = "\n".join(cleaned_lines)
            return _truncate(f"[Субтитры с {url}]:\n\n{transcript}", 6000)

        # 2. Fallback: download audio (<15 MB) and transcribe via Gemini
        aud_cmd = [
            "yt-dlp", "-f", "bestaudio", "-x", "--audio-format", "mp3",
            "--max-filesize", "16M", "-o", f"{td}/aud.%(ext)s", url.strip()
        ]
        await asyncio.to_thread(lambda: subprocess.run(aud_cmd, capture_output=True, text=True, timeout=45))
        aud_files = [os.path.join(td, fn) for fn in os.listdir(td) if fn.startswith("aud.")]
        if not aud_files:
            return "Не удалось извлечь ни субтитры, ни аудио (возможно ролик слишком большой или закрыт)."
        with open(aud_files[0], "rb") as f:
            raw_aud = f.read()
        ans = await _gemini_inline_analyze(raw_aud, "audio/mpeg", question)
        return f"[Разбор аудио с {url}]:\n\n{ans}"


async def deep_research(topic: str) -> str:
    """Multi-query web search + parallel page fetching for deep research reports."""
    queries = [topic, f"{topic} обзор разбор сравнение", f"{topic} reddit OR habr OR github"]
    search_results = await asyncio.gather(*(web_search(q) for q in queries))
    urls = []
    for block in search_results:
        for m in re.findall(r"\((https?://[^\s)]+)\)", block):
            if m not in urls and "duckduckgo.com" not in m:
                urls.append(m)
            if len(urls) >= 3:
                break
        if len(urls) >= 3:
            break

    fetched = await asyncio.gather(*(fetch_url(u) for u in urls)) if urls else []
    parts = ["=== Результаты мульти-поиска ==="]
    for q, sr in zip(queries, search_results):
        parts.append(f"\n[Запрос: {q}]\n{sr[:1200]}")
    for u, body in zip(urls, fetched):
        parts.append(f"\n[Источник: {u}]\n{body[:1500]}")
    return _truncate("\n".join(parts), 7500)


def reminder_and_tracker(
    action: str,
    text: str = "",
    when_spec: str = "",
    item_id: int = 0,
    kind: str = "",
    target: str = "",
    interval_min: int = 15,
    category: str = "",
    amount: float = 0.0,
    currency: str = "BYN",
    context: dict | None = None,
) -> str:
    """Manage reminders, background watchers, and personal SQLite ledger (expenses/ideas/notes)."""
    ctx = context or {}
    chat_id = int(ctx.get("chat_id") or os.environ.get("ALLOWED_USER_ID", "0"))
    thread_id = ctx.get("thread_id")
    act = action.lower().strip()

    if act == "remind_add":
        return storage.add_reminder(chat_id, thread_id, text, when_spec)
    if act == "remind_list":
        return storage.list_reminders()
    if act == "remind_delete":
        return storage.delete_reminder(item_id)
    if act == "watch_add":
        return storage.add_watcher(chat_id, thread_id, kind, target, interval_min)
    if act == "watch_list":
        return storage.list_watchers()
    if act == "watch_delete":
        return storage.delete_watcher(item_id)
    if act == "ledger_add":
        return storage.add_ledger(category or "note", text, amount, currency)
    if act == "ledger_query":
        return storage.query_ledger(category, text)
    return "Неизвестное action для reminder_and_tracker."


TOOL_DECLARATIONS = [
    {
        "name": "run_bash",
        "description": "Выполнить любую команду zsh/bash на MacBook пользователя (git, python, файловая система, процессы, скрипты).",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "command": {"type": "STRING", "description": "Shell команда для выполнения"}
            },
            "required": ["command"],
        },
    },
    {
        "name": "read_file",
        "description": "Прочитать локальный файл на MacBook или список файлов в директории.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "path": {"type": "STRING", "description": "Путь к файлу (поддерживается ~)"},
                "start_line": {"type": "INTEGER", "description": "Начальная строка (по умолчанию 1)"},
                "end_line": {"type": "INTEGER", "description": "Конечная строка (по умолчанию 200)"},
            },
            "required": ["path"],
        },
    },
    {
        "name": "write_file",
        "description": "Создать, перезаписать или дописать текст в локальный файл на MacBook.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "path": {"type": "STRING", "description": "Путь к файлу"},
                "content": {"type": "STRING", "description": "Содержимое для записи"},
                "append": {"type": "BOOLEAN", "description": "true чтобы дописать в конец, false чтобы перезаписать"},
            },
            "required": ["path", "content"],
        },
    },
    {
        "name": "apple_music",
        "description": "Управление Apple Music на MacBook: узнать что играет (now_playing), play, pause, next, prev, найти и запустить плейлист артиста/трека (play_query), поиск в медиатеке (search).",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action": {
                    "type": "STRING",
                    "description": "Одно из: now_playing, play, pause, next, prev, play_query, search",
                },
                "query": {"type": "STRING", "description": "Имя артиста или трека (для play_query или search)"},
            },
            "required": ["action"],
        },
    },
    {
        "name": "web_search",
        "description": "Поиск актуальной информации в интернете (погода, новости, документация, маршруты, факты).",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "query": {"type": "STRING", "description": "Поисковый запрос"}
            },
            "required": ["query"],
        },
    },
    {
        "name": "fetch_url",
        "description": "Скачать и прочитать текст веб-страницы или Google Doc (можно передать ссылку или Google Doc ID).",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "url_or_doc_id": {"type": "STRING", "description": "URL страницы, Google Doc URL или ID документа"}
            },
            "required": ["url_or_doc_id"],
        },
    },
    {
        "name": "interns_status",
        "description": "Быстро получить актуальный статус всех отслеживаемых Google Docs и количество слов в их Google Docs.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "refresh_docs": {"type": "BOOLEAN", "description": "Обновить счетчик слов прямо сейчас из Google Docs (по умолчанию true)"}
            },
        },
    },
    {
        "name": "telegram_chats",
        "description": "Найти чаты, группы или каналы в Telegram аккаунте пользователя.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "filter_query": {"type": "STRING", "description": "Подстрока названия (или пусто для всех)"}
            },
        },
    },
    {
        "name": "telegram_read",
        "description": "Прочитать последние сообщения из любого чата или канала в Telegram пользователя.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "chat_name_or_id": {"type": "STRING", "description": "Название чата, @username или числовой ID"},
                "limit": {"type": "INTEGER", "description": "Сколько сообщений прочитать (по умолчанию 15, макс 30)"},
            },
            "required": ["chat_name_or_id"],
        },
    },
    {
        "name": "telegram_send",
        "description": "Подготовить отправку обычного, голосового (send_as_voice=true) или отложенного сообщения в Telegram. Для Избранного отправляет сразу; для других контактов и чатов создает черновик и показывает пользователя кнопки ✅ Отправить / ❌ Отмена.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "chat_name_or_id": {"type": "STRING", "description": "Имя контакта/чата, @username или числовой ID"},
                "message_text": {"type": "STRING", "description": "Точный текст сообщения (или текст для озвучки)"},
                "schedule_time": {"type": "STRING", "description": "Необязательно: время отложенной отправки по Минску в формате 'HH:MM' или 'YYYY-MM-DD HH:MM'"},
                "send_as_voice": {"type": "BOOLEAN", "description": "Необязательно: озвучить текст в голосовое сообщение (.ogg) через TTS"},
            },
            "required": ["chat_name_or_id", "message_text"],
        },
    },
    {
        "name": "speak_voice",
        "description": "Озвучить текст голосом через Gemini TTS и прислать пользователя голосовое сообщение прямо в этот чат (удобно, когда он на ходу и не может читать).",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "text": {"type": "STRING", "description": "Текст для озвучки (до 1500 символов)"}
            },
            "required": ["text"],
        },
    },
    {
        "name": "run_mac",
        "description": "Выполнить команду именно на MacBook пользователя (локально на macOS или по Tailscale SSH с домашнего Linux-сервера).",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "command": {"type": "STRING", "description": "Команда zsh/osascript для MacBook"}
            },
            "required": ["command"],
        },
    },
    {
        "name": "read_skill",
        "description": "Посмотреть список всех 40+ плагинов и скиллов ('list') или прочитать инструкцию SKILL.md и скрипты любого плагина (например: 'humanize', 'ponytail', 'unslop', 'last30days', 'go-mastery', 'graphify', 'headroom', 'superpowers', 'ui-ux-pro-max', 'learnharness').",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "name": {"type": "STRING", "description": "Название плагина/скилла или 'list'"}
            },
        },
    },
    {
        "name": "apple_music_uncensor",
        "description": "Найти, скачать с обложкой iTunes и импортировать оригинальную (незацензуренную / explicit) версию трека в Apple Music на Mac.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "query": {"type": "STRING", "description": "Исполнитель и название трека"}
            },
            "required": ["query"],
        },
    },
    {
        "name": "last30days_search",
        "description": "Плагин last30days: исследование реальных мнений и трендов за последние 30 дней с Reddit, X/Twitter, YouTube, Hacker News и GitHub по любой теме.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "topic": {"type": "STRING", "description": "Тема или продукт для поиска мнений"}
            },
            "required": ["topic"],
        },
    },
    {
        "name": "context7_docs",
        "description": "Плагин Context7: получить свежую документацию и примеры API для любой библиотеки или фреймворка (React, Next.js, Go, FastAPI, Tailwind, Telethon и т.д.).",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "library_name": {"type": "STRING", "description": "Название библиотеки, например 'react', 'fastapi', 'telethon'"},
                "query": {"type": "STRING", "description": "Конкретный вопрос по API"},
            },
            "required": ["library_name", "query"],
        },
    },
    {
        "name": "create_topic",
        "description": "Создать новую форму/ветку (Forum Topic) в Telegram-форуме агента для отдельной таски, чтобы не смешивать контекст.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "name": {"type": "STRING", "description": "Короткое название ветки/таски"}
            },
            "required": ["name"],
        },
    },
    {
        "name": "send_file",
        "description": "Отправить локальный файл или изображение (код, архив, PDF, DOCX, PNG) прямо пользователя в этот чат Telegram.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "path": {"type": "STRING", "description": "Путь к файлу на диске"},
                "caption": {"type": "STRING", "description": "Необязательная подпись к файлу"},
            },
            "required": ["path"],
        },
    },
    {
        "name": "mac_peek",
        "description": "Заглянуть в MacBook пользователя: буфер обмена ('clipboard'), сделать и проанализировать скриншот экрана ('screen'), список Apple Notes ('notes_list') или поиск по содержимому Apple Notes ('notes_read').",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "mode": {"type": "STRING", "description": "'clipboard', 'screen', 'notes_list', 'notes_read'"},
                "query": {"type": "STRING", "description": "Поисковый запрос для notes_read или вопрос к скриншоту экрана"},
            },
            "required": ["mode"],
        },
    },
    {
        "name": "telegram_search_all",
        "description": "Глобальный поиск сообщений сразу по ВСЕМ чатам, группам, каналам и личке пользователя в Telegram.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "query": {"type": "STRING", "description": "Что ищем в переписках"},
                "limit": {"type": "INTEGER", "description": "Сколько результатов (по умолчанию 15, макс 25)"},
            },
            "required": ["query"],
        },
    },
    {
        "name": "telegram_read_media",
        "description": "Скачать и расшифровать/прочитать медиа или вложение из чата (голосовое, кружочек, фото, PDF, DOCX).",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "chat_name_or_id": {"type": "STRING", "description": "Название чата, @username или ID"},
                "msg_id": {"type": "INTEGER", "description": "ID сообщения (0 или не указывать = последнее медиа в чате)"},
                "question": {"type": "STRING", "description": "Что именно узнать из вложения"},
            },
            "required": ["chat_name_or_id"],
        },
    },
    {
        "name": "gdrive",
        "description": "Google Диск: поиск/список файлов, метаданные, создание папок, переименование, перемещение, копирование, корзина/удаление, выдача доступа, загрузка/скачивание.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action": {"type": "STRING", "description": "Одно из: list, search, info, mkdir, rename, move, copy, trash, delete_forever, share, upload, download"},
                "query": {"type": "STRING", "description": "Поисковый запрос (название или Drive query) для list/search"},
                "file_id": {"type": "STRING", "description": "ID или URL файла/папки"},
                "name": {"type": "STRING", "description": "Новое имя для mkdir/rename/copy/upload"},
                "folder_id": {"type": "STRING", "description": "ID или URL папки-родителя"},
                "email": {"type": "STRING", "description": "Email для share"},
                "role": {"type": "STRING", "description": "Роль для share: reader, commenter или writer"},
                "anyone": {"type": "BOOLEAN", "description": "Для share: true = доступ по ссылке для всех"},
                "local_path": {"type": "STRING", "description": "Локальный путь файла для upload/download"},
            },
            "required": ["action"],
        },
    },
    {
        "name": "gdocs",
        "description": "Google Документы: создать, прочитать (включая таблицы), дописать текст, заменить текст или перезаписать полностью.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action": {"type": "STRING", "description": "Одно из: create, read, append, replace, clear_and_write"},
                "doc_id": {"type": "STRING", "description": "ID или URL документа"},
                "title": {"type": "STRING", "description": "Заголовок при create"},
                "text": {"type": "STRING", "description": "Текст для create/append/clear_and_write"},
                "find_text": {"type": "STRING", "description": "Что искать при replace"},
                "replace_text": {"type": "STRING", "description": "На что заменить при replace"},
            },
            "required": ["action"],
        },
    },
    {
        "name": "gsheets",
        "description": "Google Таблицы: создать, узнать листы, прочитать диапазон, записать/дописать строки, добавить лист, очистить.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action": {"type": "STRING", "description": "Одно из: create, info, read, write, append, add_tab, clear"},
                "spreadsheet_id": {"type": "STRING", "description": "ID или URL таблицы"},
                "title": {"type": "STRING", "description": "Название таблицы при create"},
                "range_name": {"type": "STRING", "description": "Диапазон A1, например 'Лист1!A1:D20' или 'A1:Z100'"},
                "values_json": {"type": "STRING", "description": "JSON 2D-массив строк, например '[[\"Имя\", \"Балл\"], [\"пользователя\", 10]]'"},
                "sheet_name": {"type": "STRING", "description": "Название листа для create или add_tab"},
            },
            "required": ["action"],
        },
    },
    {
        "name": "gforms",
        "description": "Google Формы: создать форму с вопросами, посмотреть структуру, добавить вопросы, прочитать все ответы.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action": {"type": "STRING", "description": "Одно из: create, get, add_questions, responses"},
                "form_id": {"type": "STRING", "description": "ID или URL формы"},
                "title": {"type": "STRING", "description": "Название формы при create"},
                "description": {"type": "STRING", "description": "Описание формы при create"},
                "questions_json": {"type": "STRING", "description": "JSON-массив вопросов: [{\"title\":\"...\", \"type\":\"text|paragraph|choice|checkbox|dropdown|scale|date\", \"options\":[...], \"required\":true}]"},
            },
            "required": ["action"],
        },
    },
    {
        "name": "gcalendar",
        "description": "Google Календарь: посмотреть события/расписание, список календарей, создать, обновить/перенести или удалить событие (Europe/Minsk).",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action": {"type": "STRING", "description": "Одно из: list, create, update, delete, calendars"},
                "summary": {"type": "STRING", "description": "Название события для create/update"},
                "start_time": {"type": "STRING", "description": "Начало: '2026-12-01 15:00' или '2026-12-01'"},
                "end_time": {"type": "STRING", "description": "Конец (необязательно: по умолчанию +1 час)"},
                "description": {"type": "STRING", "description": "Описание события"},
                "location": {"type": "STRING", "description": "Место или ссылка на звонок"},
                "query": {"type": "STRING", "description": "Поиск по тексту события для list"},
                "event_id": {"type": "STRING", "description": "ID события для update/delete"},
                "days": {"type": "INTEGER", "description": "Сколько дней вперед смотреть в list (по умолчанию 7)"},
                "calendar_id": {"type": "STRING", "description": "ID календаря (по умолчанию 'primary')"},
            },
            "required": ["action"],
        },
    },
    {
        "name": "analyze_video_url",
        "description": "Разобрать видео по ссылке (YouTube, Reels, лекция): вытащить субтитры или аудио и сделать конспект.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "url": {"type": "STRING", "description": "Ссылка на видео"},
                "question": {"type": "STRING", "description": "Что именно извлечь или проанализировать"},
            },
            "required": ["url"],
        },
    },
    {
        "name": "deep_research",
        "description": "Глубокое исследование темы по нескольким веб-запросам и чтением лучших источников (отчет со ссылками).",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "topic": {"type": "STRING", "description": "Тема исследования"}
            },
            "required": ["topic"],
        },
    },
    {
        "name": "reminder_and_tracker",
        "description": "Проактивный планировщик, фоновые трекеры изменений и личная база трат/идей/заметок.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action": {
                    "type": "STRING",
                    "description": "Одно из: remind_add, remind_list, remind_delete, watch_add, watch_list, watch_delete, ledger_add, ledger_query",
                },
                "text": {"type": "STRING", "description": "Текст напоминания, записи в базу или поисковый фильтр"},
                "when_spec": {"type": "STRING", "description": "Для remind_add: '+20m', '+2h', '08:30', '2026-12-01 09:00', 'daily 08:15', 'weekdays 08:15', 'every 30m'"},
                "item_id": {"type": "INTEGER", "description": "ID для удаления (remind_delete / watch_delete)"},
                "kind": {"type": "STRING", "description": "Для watch_add: 'url', 'tg_chat' или 'cmd'"},
                "target": {"type": "STRING", "description": "Для watch_add: URL, название чата ТГ или bash-команда"},
                "interval_min": {"type": "INTEGER", "description": "Для watch_add: интервал проверки в минутах (мин. 2)"},
                "category": {"type": "STRING", "description": "Для ledger_add/query: 'expense', 'idea', 'note', 'password'"},
                "amount": {"type": "NUMBER", "description": "Сумма (для трат)"},
                "currency": {"type": "STRING", "description": "Валюта (по умолчанию BYN)"},
            },
            "required": ["action"],
        },
    },
    {
        "name": "save_memory",
        "description": "Запомнить важный новый факт, предпочтение или задачу пользователя на будущее (сохраняется в memory.md).",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "fact": {"type": "STRING", "description": "Краткая формулировка факта"}
            },
            "required": ["fact"],
        },
    },
    {
        "name": "notes_station",
        "description": (
            "Изолированная персональная ИИ-станция в read-only Docker поверх ./notes: "
            "гибридный RAG-поиск (BM25 + векторы) и строгий ответ только по заметкам со сносками [n] и ссылкой на файл."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action": {
                    "type": "STRING",
                    "description": "'ask' (ответ со сносками [n]), 'search' (гибридный поиск фрагментов) или 'read' (чтение файла из ./notes)",
                },
                "query": {
                    "type": "STRING",
                    "description": "Вопрос (для ask) или поисковый запрос (для search)",
                },
                "path": {
                    "type": "STRING",
                    "description": "Относительный путь к заметке внутри ./notes (для action='read', например 'welcome.md')",
                },
                "top_k": {
                    "type": "INTEGER",
                    "description": "Количество фрагментов (по умолчанию 5)",
                },
            },
            "required": ["action"],
        },
    },
]


async def notes_station(action: str = "ask", query: str = "", path: str = "", top_k: int = 5) -> str:
    """Query the isolated read-only Docker AI Station over loopback (127.0.0.1:8787)."""
    act = (action or "ask").strip().lower()
    headers = {"Content-Type": "application/json"}
    if STATION_AUTH_TOKEN:
        headers["Authorization"] = f"Bearer {STATION_AUTH_TOKEN}"

    if act == "ask":
        endpoint = "/ask"
        payload = {"question": query, "top_k": int(top_k or 5)}
    elif act == "search":
        endpoint = "/search"
        payload = {"query": query, "top_k": int(top_k or 5)}
    elif act == "read":
        endpoint = "/read"
        payload = {"path": path, "start_line": 1, "end_line": 200}
    else:
        return f"Неизвестное действие notes_station: '{act}'. Используй 'ask', 'search' или 'read'."

    try:
        async with httpx.AsyncClient(timeout=40.0) as client:
            r = await client.post(f"{STATION_URL}{endpoint}", headers=headers, json=payload)
        data = r.json()
    except Exception as exc:
        return (
            f"ИИ-станция ({STATION_URL}) недоступна: {exc}. "
            f"Запусти контейнер: cd {STATION_DIR} && docker compose --env-file ../.env up -d"
        )

    if not data.get("ok"):
        return f"ИИ-станция: {data.get('error', 'неизвестная ошибка')}"

    if act == "ask":
        return str(data.get("answer", ""))
    if act == "search":
        results = data.get("results", [])
        if not results:
            return "В заметках (./notes) ничего не найдено."
        lines = [f"Гибридный поиск ({data.get('vector_backend', 'hybrid')}):"]
        for item in results:
            lines.append(
                f"{item['footnote']} {item['file']} ({item['lines']}) — {item['heading']} "
                f"[RRF={item['rrf_score']}, BM25={item['bm25_rank']}, VEC={item['vec_rank']}]\n"
                f"{item['snippet'][:240]}"
            )
        return "\n\n".join(lines)
    return f"{data.get('file')} (L{data.get('start_line')}-L{data.get('end_line')}):\n{data.get('content', '')}"


async def execute_pending_action(action_id: str, context: dict | None = None) -> str:
    """Execute a previously user-approved outbound action exactly once."""
    item, err = APPROVAL_STORE.pop_for_execution(action_id)
    if not item:
        return err
    exec_ctx = dict(context or {})
    if item.get("origin_chat_id") and not exec_ctx.get("chat_id"):
        exec_ctx["chat_id"] = item["origin_chat_id"]
    if item.get("origin_thread_id") and not exec_ctx.get("thread_id"):
        exec_ctx["thread_id"] = item["origin_thread_id"]
    return await execute_tool(item["tool"], item.get("args", {}), context=exec_ctx, bypass_approval=True)


def cancel_pending_action(action_id: str) -> str:
    """Cancel a pending outbound action when the user taps Reject."""
    return APPROVAL_STORE.cancel(action_id)


async def execute_tool(
    name: str,
    args: dict,
    context: dict | None = None,
    bypass_approval: bool = False,
) -> str:
    """Dispatch a Gemini functionCall with security guard hook and outbound approval gate."""
    args = args or {}

    dec = station_guard.check_tool_call(name, args)
    if not dec.allowed:
        return f"BLOCKED [{dec.rule}]: {dec.reason}"

    if not bypass_approval:
        requires_btn, summary = station_approval.needs_approval(name, args)
        if requires_btn:
            ctx = context or {}
            bot_token = ctx.get("bot_token") or os.environ.get("TELEGRAM_BOT_TOKEN", "")
            chat_id = ctx.get("chat_id")
            thread_id = ctx.get("thread_id")
            record = APPROVAL_STORE.create(name, args, summary, context=ctx)
            if not bot_token or not chat_id:
                return (
                    f"Требуется подтверждение кнопкой в Telegram (id={record['id']}): {summary}. "
                    f"Выполнение без кнопки заблокировано."
                )
            _, msg = await station_approval.send_approval_prompt(record, bot_token, chat_id, thread_id=thread_id)
            return msg

    result = await _execute_tool_inner(name, args, context=context)
    return station_guard.redact_secrets(str(result))


async def _execute_tool_inner(name: str, args: dict, context: dict | None = None) -> str:
    """Internal tool dispatcher after guard and approval checks have passed."""
    if name == "notes_station":
        return await notes_station(
            args.get("action", "ask"),
            args.get("query", ""),
            args.get("path", ""),
            args.get("top_k", 5),
        )
    if name == "run_bash":
        return await asyncio.to_thread(run_bash, args.get("command", ""))
    if name == "run_mac":
        return await asyncio.to_thread(run_mac, args.get("command", ""))
    if name == "read_file":
        return await asyncio.to_thread(
            read_file, args.get("path", ""), args.get("start_line", 1), args.get("end_line", 200)
        )
    if name == "write_file":
        return await asyncio.to_thread(
            write_file, args.get("path", ""), args.get("content", ""), bool(args.get("append", False))
        )
    if name == "send_file":
        return await send_file(args.get("path", ""), args.get("caption", ""), context=context)
    if name == "mac_peek":
        return await mac_peek(args.get("mode", "clipboard"), args.get("query", ""), context=context)
    if name == "apple_music":
        return await asyncio.to_thread(apple_music, args.get("action", "now_playing"), args.get("query", ""))
    if name == "web_search":
        return await web_search(args.get("query", ""))
    if name == "fetch_url":
        return await fetch_url(args.get("url_or_doc_id", ""))
    if name == "deep_research":
        return await deep_research(args.get("topic", ""))
    if name == "analyze_video_url":
        return await analyze_video_url(args.get("url", ""), args.get("question", "Сделай конспект видео с таймкодами"))
    if name == "gdrive":
        return await asyncio.to_thread(
            gsuite.gdrive,
            args.get("action", "list"),
            args.get("query", ""),
            args.get("file_id", ""),
            args.get("name", ""),
            args.get("folder_id", ""),
            args.get("email", ""),
            args.get("role", "reader"),
            bool(args.get("anyone", False)),
            args.get("local_path", ""),
        )
    if name == "gdocs":
        return await asyncio.to_thread(
            gsuite.gdocs,
            args.get("action", "read"),
            args.get("doc_id", ""),
            args.get("title", ""),
            args.get("text", ""),
            args.get("find_text", ""),
            args.get("replace_text", ""),
        )
    if name == "gsheets":
        return await asyncio.to_thread(
            gsuite.gsheets,
            args.get("action", "read"),
            args.get("spreadsheet_id", ""),
            args.get("title", ""),
            args.get("range_name", "A1:Z100"),
            args.get("values_json", ""),
            args.get("sheet_name", ""),
        )
    if name == "gforms":
        return await asyncio.to_thread(
            gsuite.gforms,
            args.get("action", "get"),
            args.get("form_id", ""),
            args.get("title", ""),
            args.get("description", ""),
            args.get("questions_json", ""),
        )
    if name == "gcalendar":
        return await asyncio.to_thread(
            gsuite.gcalendar,
            args.get("action", "list"),
            args.get("summary", ""),
            args.get("start_time", ""),
            args.get("end_time", ""),
            args.get("description", ""),
            args.get("location", ""),
            args.get("query", ""),
            args.get("event_id", ""),
            args.get("days", 7),
            args.get("calendar_id", "primary"),
        )
    if name == "interns_status":
        return await interns_status(bool(args.get("refresh_docs", True)))
    if name == "telegram_chats":
        return await telegram_chats(args.get("filter_query", ""))
    if name == "telegram_read":
        return await telegram_read(args.get("chat_name_or_id", ""), args.get("limit", 15))
    if name == "telegram_search_all":
        return await telegram_search_all(args.get("query", ""), args.get("limit", 15))
    if name == "telegram_read_media":
        return await telegram_read_media(args.get("chat_name_or_id", ""), args.get("msg_id", 0), args.get("question", ""))
    if name == "telegram_send":
        return await telegram_send(
            args.get("chat_name_or_id", ""),
            args.get("message_text", ""),
            args.get("schedule_time", ""),
            bool(args.get("send_as_voice", False)),
            context=context,
        )
    if name == "speak_voice":
        return await speak_voice(args.get("text", ""), context=context)
    if name == "reminder_and_tracker":
        return await asyncio.to_thread(
            reminder_and_tracker,
            args.get("action", ""),
            args.get("text", ""),
            args.get("when_spec", ""),
            args.get("item_id", 0),
            args.get("kind", ""),
            args.get("target", ""),
            args.get("interval_min", 15),
            args.get("category", ""),
            args.get("amount", 0.0),
            args.get("currency", "BYN"),
            context,
        )
    if name == "read_skill":
        return await asyncio.to_thread(read_skill, args.get("name", ""))
    if name == "apple_music_uncensor":
        return await asyncio.to_thread(apple_music_uncensor, args.get("query", ""))
    if name == "last30days_search":
        return await asyncio.to_thread(last30days_search, args.get("topic", ""))
    if name == "context7_docs":
        return await context7_docs(args.get("library_name", ""), args.get("query", ""))
    if name == "create_topic":
        return await create_topic(args.get("name", ""), context=context)
    if name == "save_memory":
        return await asyncio.to_thread(save_memory, args.get("fact", ""))
    return f"Неизвестный инструмент: {name}"
