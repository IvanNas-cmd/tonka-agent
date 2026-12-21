#!/usr/bin/env python3
"""
tonka_agent v4.0 - Autonomous Multi-Topic Personal AI Agent & Workspace Assistant.
Features:
- Newest Gemini 4 / 3.8 / 3.5 model cascade with automatic 429/503/timeout failover
- Per-topic isolated conversation histories (Telegram Forum Topics & Threaded Mode)
- Live step-by-step action streaming via message editing + clickable links
- Full plugin integration (Apple Music + Uncensor, Telegram read/send/schedule,
  Google Docs public fetch, Context7, Last30Days, Skills router, Mac bash)
- Voice messages and photos multimodal understanding
"""

import os
import re
import sys
import time
import uuid
import html
import json
import base64
import hashlib
import asyncio
import logging
from logging.handlers import RotatingFileHandler
import httpx
from datetime import datetime
from dotenv import load_dotenv

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(BASE_DIR, ".env"))

import storage
import gsuite
from tools import (
    TOOL_DECLARATIONS,
    MEMORY_FILE,
    execute_tool,
    run_bash,
    apple_music,
    interns_status,
    create_topic,
    fetch_url,
    telegram_read,
    execute_pending_send,
    cancel_pending_send,
    notes_station,
    execute_pending_action,
    cancel_pending_action,
)

LOG_DIR = os.environ.get(
    "LOG_DIR",
    os.path.join(BASE_DIR, "logs"),
)
HISTORY_DIR = os.path.join(BASE_DIR, "histories")
os.makedirs(LOG_DIR, exist_ok=True)
os.makedirs(HISTORY_DIR, exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        RotatingFileHandler(
            os.path.join(LOG_DIR, "tonka_agent.log"),
            maxBytes=5 * 1024 * 1024,
            backupCount=3,
            encoding="utf-8",
        ),
        logging.StreamHandler(sys.stdout),
    ],
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logger = logging.getLogger("tonka_agent")

_RECENT_TTL = 1800
_pending_retries: dict[str, dict] = {}
_pending_gauth_chats: dict[tuple[int, int | None], float] = {}
_awaiting_notes_chats: dict[tuple[int, int | None], float] = {}
_bg_tasks: set[asyncio.Task] = set()


def _prune_dict_ttl(store: dict, ttl_sec: int = _RECENT_TTL) -> None:
    cutoff = time.time() - ttl_sec
    for k in [k for k, v in store.items() if (v.get("ts", 0) if isinstance(v, dict) else v) < cutoff]:
        store.pop(k, None)


def _parse_slash_command(text: str) -> tuple[str, str]:
    """Parse '/cmd@BotName args' without truncating '@' inside arguments."""
    s = (text or "").strip()
    if not s.startswith("/"):
        return "", s
    head, sep, tail = s.partition(" ")
    cmd = head.split("@", 1)[0].lower()
    return cmd, f"{cmd}{sep}{tail}".strip()

BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
GEMINI_API_KEY = os.environ["GEMINI_API_KEY"]
GEMINI_PROXY = os.environ.get("GEMINI_PROXY", "").strip() or None
OPENROUTER_API_KEY = os.environ.get("OPENROUTER_API_KEY", "").strip()
ALLOWED_USER_ID = int(os.environ.get("ALLOWED_USER_ID", "0"))
FORUM_CHAT_ID = os.environ.get("FORUM_CHAT_ID", "").strip()

API_BASE = f"https://api.telegram.org/bot{BOT_TOKEN}"
FILE_BASE = f"https://api.telegram.org/file/bot{BOT_TOKEN}"

DEFAULT_MODELS = [
    "gemini-4-hydrogen",
    "gemini-3.5-flash-lite",
    "gemini-flash-lite-latest",
    "gemini-3.8-flash",
    "gemma-4-26b-a4b-it",
    "gemini-3-flash-preview",
    "gemma-4-31b-it",
]
pinned_model: str | None = None


def load_memory() -> str:
    if os.path.exists(MEMORY_FILE):
        with open(MEMORY_FILE, "r", encoding="utf-8") as f:
            return f.read().strip()
    return ""


def build_system_prompt(thread_id: int | None = None) -> str:
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M (%A)")
    memory_txt = load_memory()
    host_label = "MacBook" if sys.platform == "darwin" else "домашнем Ubuntu-сервере (со связкой к MacBook)"
    thread_note = f" (сейчас ты в отдельной ветке/форме thread_id={thread_id})" if thread_id else ""
    return f"""Ты — персональный AI-AI-агент, работающий постоянно на его {host_label}{thread_note}.
Локальное время в Минске: {now_str}.

Постоянная память о пользователя, его проектах и вкусах:
---
{memory_txt}
---

Плагины и инструменты (используй автономно, без лишних вопросов):
- **Telegram и переговоры**: `telegram_chats`, `telegram_read`, `telegram_search_all` (глобальный поиск по ВСЕМ чатам и ЛС), `telegram_read_media` (расшифровка чужих ГС, кружочков, фото, PDF, DOCX из чатов), `telegram_send` (с кнопками ✅ Отправить / ❌ Отмена, отложкой по Минску и `send_as_voice=true`), `create_topic` (новая ветка-форма под таску).
- **Голос и Видео**: `speak_voice` (озвучить ответ голосом пользователя), `analyze_video_url` (разбор YouTube/Reels/лекций через `yt-dlp` + субтитры/аудио).
- **Google Workspace (Диск, Доки, Таблицы, Формы, Календарь)**: `gdrive` (поиск, папки, шаринг, перенос, загрузка/скачивание), `gdocs` (создание/чтение/правка/замена), `gsheets` (создание/чтение/запись/добавление строк), `gforms` (создание форм, вопросы, ответы), `gcalendar` (расписание, создание/перенос/удаление встреч в `Europe/Minsk`).
- **Изолированная ИИ-станция по `./notes` (Docker read-only + гибридный RAG)**: `notes_station` (`ask` / `search` / `read`) — строгие ответы ТОЛЬКО по файлам из `./notes` со сносками `[n]` и ссылкой на файл (если данных нет — прямо так и говорит).
- **MacBook, Заметки и Файлы**: `mac_peek` (`clipboard`, `screen` — скриншот и разбор экрана, `notes_list` / `notes_read` — Apple Notes), `read_file` (читает текст, `.pdf` и `.docx`), `write_file`, `send_file` (кидает готовый файл пользователя в чат), `run_bash`, `run_mac`.
- **Стажерка / Публичные ссылки**: `interns_status` (счетчики слов и прямые ссылки на доки), `fetch_url` (читает открытые Google Docs/Sheets и сайты).
- **Проактивность и Личная база**: `reminder_and_tracker` — напоминания (`+20m`, `08:30`, `daily 08:15`, `weekdays 08:15`, `every 30m`), фоновые трекеры изменений (`url`, `tg_chat`, `cmd`), учет трат/идей/заметок в SQLite (`ledger_add`, `ledger_query`).
- **Музыка и Знания**: `apple_music`, `apple_music_uncensor`, `web_search`, `deep_research` (мульти-поиск с отчетом и ссылками), `read_skill` (все 40+ плагинов: `humanize`, `ponytail`, `unslop`, `last30days`, `go-mastery`, `graphify`, `headroom`, `superpowers`, `ui-ux-pro-max`, `learnharness`), `last30days_search`, `context7_docs`, `save_memory`.

Правила работы:
1. Если нужен факт, статус чата/дока, код, трек или поиск — СНАЧАЛА вызывай инструмент. Никогда не выдумывай и не говори «сейчас сделаю», не вызвав инструмент.
2. Когда пользователя просит написать кому-то или договориться в чате — сначала при необходимости почитай переписку (`telegram_read`), затем вызови `telegram_send` (она сама покажет пользователя кнопки подтверждения ✅ Отправить / ❌ Отмена, ничего лишнего от его имени без тапа не уйдет).
3. Если пользователя просит применить стиль или навык (очеловечить текст -> `humanize`, минималистичный код -> `ponytail`, дизайн -> `unslop`, тренды -> `last30days_search`, доки -> `context7_docs`) — подгрузи нужный скилл через `read_skill` или вызови готовый инструмент.
4. Всегда прикладывай **прямые кликабельные ссылки** (URL на Google Docs, чаты `t.me/...`, источники из `web_search`, созданные топики) в ответе, когда ссылаешься на документы, сайты или ветки.
5. Отвечай живо, кратко и по делу, без AI-штампов и канцелярита."""


def _history_path(chat_id: int, thread_id: int | None) -> str:
    tid = thread_id or 0
    return os.path.join(HISTORY_DIR, f"chat_{chat_id}_t{tid}.json")


def load_history(chat_id: int, thread_id: int | None) -> list:
    path = _history_path(chat_id, thread_id)
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, list):
                return data[-20:]
        except Exception:
            pass
    return []


def save_history(chat_id: int, thread_id: int | None, history: list) -> None:
    path = _history_path(chat_id, thread_id)
    try:
        trimmed = history[-20:]
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(trimmed, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except Exception as e:
        logger.warning(f"Failed saving history: {e}")


async def download_telegram_file(client: httpx.AsyncClient, file_id: str) -> tuple[bytes, str] | None:
    try:
        r = await client.get(f"{API_BASE}/getFile", params={"file_id": file_id})
        if r.status_code != 200 or not r.json().get("ok"):
            return None
        file_path = r.json()["result"]["file_path"]
        fr = await client.get(f"{FILE_BASE}/{file_path}", timeout=30.0)
        if fr.status_code != 200:
            return None
        return fr.content, file_path
    except Exception as e:
        logger.error(f"File download error: {e}")
        return None


def _get_model_order() -> list[str]:
    if pinned_model:
        return [pinned_model] + [m for m in DEFAULT_MODELS if m != pinned_model]
    return list(DEFAULT_MODELS)


def _to_openai_schema(schema: dict) -> dict:
    if not isinstance(schema, dict):
        return schema
    out = {}
    for k, v in schema.items():
        if k == "type" and isinstance(v, str):
            out[k] = v.lower()
        elif isinstance(v, dict):
            out[k] = _to_openai_schema(v)
        elif isinstance(v, list):
            out[k] = [_to_openai_schema(x) for x in v]
        else:
            out[k] = v
    return out


async def _openai_fallback(
    client: httpx.AsyncClient, contents: list, system_prompt: str, use_tools: bool, reason: str
) -> tuple[dict, str]:
    """Fallback to OpenRouter (if configured) or Pollinations when Gemini blocks region/quota."""
    messages = [{"role": "system", "content": system_prompt}]
    for item in contents:
        role = "assistant" if item.get("role") == "model" else "user"
        parts = item.get("parts", [])
        text_buf = []
        tool_calls = []
        tool_results = []
        for idx, p in enumerate(parts):
            if "text" in p:
                text_buf.append(p["text"])
            elif "functionCall" in p:
                fc = p["functionCall"]
                tool_calls.append({
                    "id": f"call_{fc['name']}_{idx}",
                    "type": "function",
                    "function": {"name": fc["name"], "arguments": json.dumps(fc.get("args", {}), ensure_ascii=False)},
                })
            elif "functionResponse" in p:
                fr = p["functionResponse"]
                tool_results.append(f"[{fr['name']}]: {fr.get('response', {}).get('result', '')}")
        if tool_results:
            messages.append({"role": "user", "content": "\n".join(tool_results)})
        elif tool_calls:
            messages.append({"role": "assistant", "content": "\n".join(text_buf) or "", "tool_calls": tool_calls})
        elif text_buf:
            messages.append({"role": role, "content": "\n".join(text_buf)})

    oai_tools = None
    if use_tools:
        oai_tools = [
            {
                "type": "function",
                "function": {
                    "name": t["name"],
                    "description": t["description"],
                    "parameters": _to_openai_schema(t["parameters"]),
                },
            }
            for t in TOOL_DECLARATIONS
        ]

    endpoints = []
    if OPENROUTER_API_KEY:
        endpoints.append((
            "https://openrouter.ai/api/v1/chat/completions",
            {"Authorization": f"Bearer {OPENROUTER_API_KEY}", "Content-Type": "application/json"},
            "google/gemini-2.5-flash-preview:free",
            "openrouter-fallback",
        ))
    endpoints.append((
        "https://text.pollinations.ai/openai/v1/chat/completions",
        {"Content-Type": "application/json"},
        "openai-fast",
        "pollinations-fallback",
    ))

    for url, headers, model_name, tag in endpoints:
        payload: dict = {"model": model_name, "messages": messages}
        if oai_tools:
            payload["tools"] = oai_tools
        try:
            r = await client.post(url, headers=headers, json=payload, timeout=25.0)
            if r.status_code == 200:
                msg = r.json()["choices"][0]["message"]
                g_parts = []
                if msg.get("content"):
                    g_parts.append({"text": msg["content"]})
                for tc in msg.get("tool_calls", []) or []:
                    fn = tc.get("function", {})
                    try:
                        args_obj = json.loads(fn.get("arguments") or "{}")
                    except Exception:
                        args_obj = {}
                    g_parts.append({"functionCall": {"name": fn.get("name", ""), "args": args_obj}})
                if g_parts:
                    return {"candidates": [{"content": {"role": "model", "parts": g_parts}}]}, f"{tag} ({reason})"
            logger.warning(f"Fallback {tag} returned {r.status_code}: {r.text[:200]}")
        except Exception as e:
            logger.warning(f"Fallback {tag} error: {e}")

    return {"error": f"Gemini недоступен ({reason}), и резервный сервис тоже ответил ошибкой (возможно, выключен VPN на Mac — в РБ Gemini API блокирует регион)."}, ""


async def call_gemini(client: httpx.AsyncClient, contents: list, system_prompt: str, use_tools: bool = True) -> tuple[dict, str]:
    payload = {
        "systemInstruction": {"parts": [{"text": system_prompt}]},
        "contents": contents,
    }
    if use_tools:
        payload["tools"] = [{"functionDeclarations": TOOL_DECLARATIONS}]

    last_err = "Нет доступных моделей"
    for model in _get_model_order():
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={GEMINI_API_KEY}"
        try:
            resp = await client.post(url, json=payload, timeout=20.0)
            if resp.status_code == 200:
                return resp.json(), model
            err_txt = resp.text[:250]
            logger.warning(f"Model {model} returned {resp.status_code}: {err_txt}")
            last_err = f"{model} -> HTTP {resp.status_code}"
            if resp.status_code == 400 and "location is not supported" in err_txt.lower():
                return await _openai_fallback(client, contents, system_prompt, use_tools, "VPN выключен")
            if resp.status_code in (429, 500, 502, 503, 504, 404):
                continue
            if resp.status_code == 400 and ("system" in err_txt.lower() or "tool" in err_txt.lower()):
                continue
            return {"error": err_txt}, model
        except Exception as e:
            logger.warning(f"Request error on {model}: {e}")
            last_err = f"{model} -> {type(e).__name__}"
            continue
    return await _openai_fallback(client, contents, system_prompt, use_tools, last_err)


def _md_to_tg_html(text: str) -> str:
    """Convert common Markdown (**bold**, `code`, ```block```, [label](url)) to Telegram HTML safely."""
    escaped = html.escape(text)
    escaped = re.sub(r"```(?:\w+\n)?(.*?)```", r"<pre>\1</pre>", escaped, flags=re.S)
    escaped = re.sub(r"`([^`\n]+)`", r"<code>\1</code>", escaped)
    escaped = re.sub(r"\[([^\]]+)\]\((https?://[^\s)]+)\)", r'<a href="\2">\1</a>', escaped)
    escaped = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", escaped)
    return escaped


async def send_message(
    client: httpx.AsyncClient,
    chat_id: int,
    text: str,
    thread_id: int | None = None,
    parse_mode: str = "HTML",
    disable_web_page_preview: bool = True,
    reply_markup: dict | None = None,
) -> int | None:
    """Send message (optionally to a Forum Topic thread) and return first sent message_id."""
    max_len = 3900
    first_id = None
    chunks = [text[i : i + max_len] for i in range(0, max(1, len(text)), max_len)]
    for idx, chunk in enumerate(chunks):
        formatted = _md_to_tg_html(chunk) if parse_mode == "HTML" else chunk
        payload: dict = {
            "chat_id": chat_id,
            "text": formatted,
            "disable_web_page_preview": disable_web_page_preview,
        }
        if thread_id:
            payload["message_thread_id"] = thread_id
        if parse_mode:
            payload["parse_mode"] = parse_mode
        if reply_markup and idx == len(chunks) - 1:
            payload["reply_markup"] = reply_markup
        try:
            r = await client.post(f"{API_BASE}/sendMessage", json=payload)
            if r.status_code != 200 and parse_mode:
                fallback_payload = {
                    "chat_id": chat_id,
                    "text": chunk,
                    "disable_web_page_preview": disable_web_page_preview,
                }
                if thread_id:
                    fallback_payload["message_thread_id"] = thread_id
                if reply_markup and idx == len(chunks) - 1:
                    fallback_payload["reply_markup"] = reply_markup
                r = await client.post(f"{API_BASE}/sendMessage", json=fallback_payload)
            if r.status_code == 200 and first_id is None:
                first_id = r.json().get("result", {}).get("message_id")
        except Exception as e:
            logger.error(f"Error sending message: {e}")
    return first_id


async def edit_message(
    client: httpx.AsyncClient,
    chat_id: int,
    message_id: int,
    text: str,
    parse_mode: str = "HTML",
    reply_markup: dict | None = None,
):
    formatted = _md_to_tg_html(text[:3900]) if parse_mode == "HTML" else text[:3900]
    payload: dict = {
        "chat_id": chat_id,
        "message_id": message_id,
        "text": formatted,
        "disable_web_page_preview": True,
    }
    if parse_mode:
        payload["parse_mode"] = parse_mode
    if reply_markup is not None:
        payload["reply_markup"] = reply_markup
    try:
        r = await client.post(f"{API_BASE}/editMessageText", json=payload)
        if r.status_code != 200 and parse_mode:
            fb: dict = {"chat_id": chat_id, "message_id": message_id, "text": text[:3900]}
            if reply_markup is not None:
                fb["reply_markup"] = reply_markup
            await client.post(f"{API_BASE}/editMessageText", json=fb)
    except Exception:
        pass


def _build_main_menu_markup() -> dict:
    return {
        "inline_keyboard": [
            [
                {"text": "📚 Заметки", "callback_data": "ui:notes_prompt"},
                {"text": "📅 Календарь", "callback_data": "ui:cal:7"},
                {"text": "⏰ Напоминания", "callback_data": "ui:rem"},
            ],
            [
                {"text": "🎵 Музыка", "callback_data": "ui:music"},
                {"text": "🤖 Модель", "callback_data": "ui:model"},
                {"text": "⚙️ Статус", "callback_data": "ui:status"},
            ],
            [
                {"text": "📊 Дайджест", "callback_data": "ui:digest"},
                {"text": "🧹 Сброс ветки", "callback_data": "ui:reset"},
            ],
        ]
    }


def _build_model_markup() -> dict:
    quick_models = [
        "gemini-4-hydrogen",
        "gemini-3.5-flash-lite",
        "gemini-3.8-flash",
        "gemma-4-31b-it",
    ]
    rows: list[list[dict]] = []
    for i in range(0, len(quick_models), 2):
        row = []
        for m in quick_models[i : i + 2]:
            label = f"• {m}" if pinned_model == m else m
            row.append({"text": label, "callback_data": f"setmodel:{m}"})
        rows.append(row)
    auto_lbl = "• 🔄 Автокаскад" if pinned_model is None else "🔄 Автокаскад"
    rows.append([{"text": auto_lbl, "callback_data": "setmodel:auto"}])
    return {"inline_keyboard": rows}


def _build_cal_markup(days: int = 7) -> dict:
    return {
        "inline_keyboard": [[
            {"text": "📅 7 дней", "callback_data": "ui:cal:7"},
            {"text": "📆 14 дней", "callback_data": "ui:cal:14"},
            {"text": "🔄 Обновить", "callback_data": f"ui:cal:{days}"},
        ]]
    }


def _build_music_markup() -> dict:
    return {
        "inline_keyboard": [
            [
                {"text": "▶️ Play", "callback_data": "mus:play"},
                {"text": "⏸ Pause", "callback_data": "mus:pause"},
                {"text": "⏭ Next", "callback_data": "mus:next"},
            ],
            [{"text": "🔄 Обновить", "callback_data": "ui:music"}],
        ]
    }


def _build_reminders_view() -> tuple[str, dict]:
    rem_rows = storage.list_active_reminders()
    watch_rows = storage.list_active_watchers()
    txt = storage.list_reminders() + "\n\n" + storage.list_watchers()
    kb_rows: list[list[dict]] = []
    del_btns: list[dict] = []
    for r in rem_rows[:6]:
        del_btns.append({"text": f"🗑 Нап. #{r['id']}", "callback_data": f"del_rem:{r['id']}"})
    for w in watch_rows[:6]:
        del_btns.append({"text": f"🗑 Трек. #{w['id']}", "callback_data": f"del_watch:{w['id']}"})
    for i in range(0, len(del_btns), 2):
        kb_rows.append(del_btns[i : i + 2])
    kb_rows.append([{"text": "🔄 Обновить", "callback_data": "ui:rem"}])
    return txt, {"inline_keyboard": kb_rows}


async def _get_server_status_text() -> str:
    disk = await asyncio.to_thread(run_bash, "df -h / | tail -n 1 | awk '{print $4 \" свободно из \" $2}'")
    uptime = await asyncio.to_thread(run_bash, "uptime | sed 's/.*up //' | sed 's/, [0-9]* user.*//'")
    if sys.platform == "darwin":
        batt = await asyncio.to_thread(run_bash, "pmset -g batt | grep -E 'InternalBattery|[0-9]+%'")
        return f"MacBook\nБатарея: {batt}\nДиск: {disk}\nАптайм: {uptime}"
    ram = await asyncio.to_thread(run_bash, "LC_ALL=C free -h | awk '/Mem:/ {print $3 \"/\" $2}'")
    return f"Ubuntu Server\nRAM: {ram}\nДиск: {disk}\nАптайм: {uptime}"


def _format_step_preview(fname: str, fargs: dict) -> str:
    arg_s = ", ".join(f"{k}={str(v)[:35]}" for k, v in fargs.items())
    return f"{fname}({arg_s})" if arg_s else f"{fname}()"


async def run_agent_turn(
    tg_client: httpx.AsyncClient,
    chat_id: int,
    thread_id: int | None,
    user_parts: list,
    history_text_summary: str,
    history: list,
) -> str:
    """Runs multi-step ReAct loop with live status updates in Telegram."""
    system_prompt = build_system_prompt(thread_id)
    turn_contents = list(history) + [{"role": "user", "parts": user_parts}]

    status_msg_id = await send_message(
        tg_client, chat_id, "⏳ Думаю...", thread_id=thread_id, parse_mode=""
    )
    action_lines: list[str] = []
    used_model = _get_model_order()[0]
    tool_ctx = {
        "chat_id": chat_id,
        "thread_id": thread_id,
        "forum_chat_id": FORUM_CHAT_ID or chat_id,
        "bot_token": BOT_TOKEN,
    }

    final_text = ""
    async with httpx.AsyncClient(
        transport=httpx.AsyncHTTPTransport(local_address="0.0.0.0", proxy=GEMINI_PROXY), timeout=30.0
    ) as ai_client:
        for step in range(12):
            action_payload: dict = {"chat_id": chat_id, "action": "typing"}
            if thread_id:
                action_payload["message_thread_id"] = thread_id
            await tg_client.post(f"{API_BASE}/sendChatAction", json=action_payload)

            data, model_used = await call_gemini(ai_client, turn_contents, system_prompt, use_tools=True)
            if model_used:
                used_model = model_used

            if "error" in data and "candidates" not in data:
                if status_msg_id:
                    await edit_message(tg_client, chat_id, status_msg_id, f"❌ Ошибка: {str(data['error'])[:250]}", parse_mode="")
                return f"Ошибка API: {str(data['error'])[:300]}"

            candidates = data.get("candidates", [])
            if not candidates:
                return "Модель вернула пустой ответ."

            model_content = candidates[0].get("content", {})
            parts = model_content.get("parts", [])
            turn_contents.append({"role": "model", "parts": parts})

            fn_calls = [p["functionCall"] for p in parts if "functionCall" in p]
            text_pieces = [p["text"] for p in parts if "text" in p and p["text"].strip()]

            if not fn_calls:
                final_text = "\n".join(text_pieces).strip()
                break

            fn_responses = []
            for fc in fn_calls:
                fname = fc["name"]
                fargs = fc.get("args", {})
                preview = _format_step_preview(fname, fargs)
                logger.info(f"[Step {step+1} · {used_model}] Tool: {preview}")

                if status_msg_id:
                    live_trace = f"⚙️ **Работаю** (`{used_model}`):\n" + "\n".join(action_lines + [f"⏳ `{preview}`"])
                    await edit_message(tg_client, chat_id, status_msg_id, live_trace)

                try:
                    result = await execute_tool(fname, fargs, context=tool_ctx)
                except Exception as e:
                    result = f"Tool exception: {e}"

                short_obs = str(result).replace("\n", " ")[:90]
                action_lines.append(f"✓ `{preview}` → {short_obs}")

                fn_responses.append({
                    "functionResponse": {
                        "name": fname,
                        "response": {"result": str(result)},
                    }
                })

            turn_contents.append({"role": "user", "parts": fn_responses})
        else:
            if not final_text:
                turn_contents.append({
                    "role": "user",
                    "parts": [{"text": "Лимит шагов исчерпан. Ответь пользователя по сути на основе собранных данных и приложи ссылки если есть."}],
                })
                summary_data, m2 = await call_gemini(ai_client, turn_contents, system_prompt, use_tools=False)
                if m2:
                    used_model = m2
                cands = summary_data.get("candidates", [])
                if cands:
                    sparts = cands[0].get("content", {}).get("parts", [])
                    final_text = "\n".join(p["text"] for p in sparts if "text" in p).strip()
                if not final_text:
                    final_text = "Уперся в лимит 12 шагов, попробуй уточнить запрос."

    if status_msg_id:
        if action_lines:
            trace_hdr = f"✓ **Шаги агента** (`{used_model}`):\n" + "\n".join(action_lines[-8:])
            await edit_message(tg_client, chat_id, status_msg_id, trace_hdr)
        else:
            await tg_client.post(
                f"{API_BASE}/deleteMessage",
                json={"chat_id": chat_id, "message_id": status_msg_id},
            )

    if final_text:
        history.append({"role": "user", "parts": [{"text": history_text_summary}]})
        history.append({"role": "model", "parts": [{"text": final_text}]})
        save_history(chat_id, thread_id, history)

    return final_text or "(пустой ответ)"


async def handle_callback(client: httpx.AsyncClient, cb: dict):
    global pinned_model
    cb_id = cb.get("id")
    user_id = cb.get("from", {}).get("id")
    if user_id != ALLOWED_USER_ID:
        await client.post(f"{API_BASE}/answerCallbackQuery", json={"callback_query_id": cb_id, "text": "Доступ закрыт", "show_alert": True})
        return

    data_str = cb.get("data", "")
    msg = cb.get("message", {})
    chat_id = msg.get("chat", {}).get("id")
    msg_id = msg.get("message_id")
    thread_id = msg.get("message_thread_id")

    await client.post(f"{API_BASE}/answerCallbackQuery", json={"callback_query_id": cb_id})

    if data_str.startswith("send:"):
        draft_id = data_str.split(":", 1)[1]
        if chat_id and msg_id:
            await edit_message(client, chat_id, msg_id, "⏳ Отправляю...", parse_mode="")
        res = await execute_pending_send(draft_id)
        if chat_id and msg_id:
            await edit_message(client, chat_id, msg_id, f"✅ {res}", parse_mode="", reply_markup={"inline_keyboard": []})
            hist = load_history(chat_id, thread_id)
            hist.append({"role": "model", "parts": [{"text": f"[Подтверждено кнопкой]: {res}"}]})
            save_history(chat_id, thread_id, hist)
        return

    if data_str.startswith("cancel:"):
        draft_id = data_str.split(":", 1)[1]
        res = cancel_pending_send(draft_id)
        if chat_id and msg_id:
            await edit_message(client, chat_id, msg_id, f"❌ {res}", parse_mode="", reply_markup={"inline_keyboard": []})
        return

    if data_str.startswith("act_ok:"):
        action_id = data_str.split(":", 1)[1]
        if chat_id and msg_id:
            await edit_message(client, chat_id, msg_id, "⏳ Выполняю подтверждённое действие...", parse_mode="")
        res = await execute_pending_action(
            action_id,
            context={"bot_token": BOT_TOKEN, "chat_id": chat_id, "thread_id": thread_id},
        )
        if chat_id and msg_id:
            await edit_message(
                client, chat_id, msg_id, f"✅ Выполнено:\n{str(res)[:3500]}", parse_mode="", reply_markup={"inline_keyboard": []}
            )
            hist = load_history(chat_id, thread_id)
            hist.append({"role": "model", "parts": [{"text": f"[Подтверждено кнопкой]: {str(res)[:1000]}"}]})
            save_history(chat_id, thread_id, hist)
        return

    if data_str.startswith("act_no:"):
        action_id = data_str.split(":", 1)[1]
        res = cancel_pending_action(action_id)
        if chat_id and msg_id:
            await edit_message(client, chat_id, msg_id, f"❌ {res}", parse_mode="", reply_markup={"inline_keyboard": []})
        return

    if data_str.startswith("setmodel:"):
        arg = data_str.split(":", 1)[1]
        pinned_model = None if arg == "auto" else arg
        cur = pinned_model or "автокаскад"
        txt = f"Текущий режим: <code>{cur}</code>\nКаскад: " + " → ".join(_get_model_order())
        if chat_id and msg_id:
            await edit_message(client, chat_id, msg_id, txt, parse_mode="HTML", reply_markup=_build_model_markup())
        return

    if data_str.startswith("del_rem:"):
        storage.delete_reminder(int(data_str.split(":", 1)[1]))
        txt, markup = _build_reminders_view()
        if chat_id and msg_id:
            await edit_message(client, chat_id, msg_id, txt, parse_mode="", reply_markup=markup)
        return

    if data_str.startswith("del_watch:"):
        storage.delete_watcher(int(data_str.split(":", 1)[1]))
        txt, markup = _build_reminders_view()
        if chat_id and msg_id:
            await edit_message(client, chat_id, msg_id, txt, parse_mode="", reply_markup=markup)
        return

    if data_str.startswith("mus:"):
        act = data_str.split(":", 1)[1]
        if act in ("play", "pause", "next"):
            await asyncio.to_thread(apple_music, act)
        np = await asyncio.to_thread(apple_music, "now_playing")
        if chat_id and msg_id:
            await edit_message(client, chat_id, msg_id, np, parse_mode="", reply_markup=_build_music_markup())
        return

    if data_str.startswith("ui:"):
        sub = data_str.split(":", 1)[1]
        if sub == "menu" and chat_id:
            await send_message(client, chat_id, "Пульт управления <b>tonka_agent</b>:", thread_id=thread_id, reply_markup=_build_main_menu_markup())
        elif sub == "notes_prompt" and chat_id:
            _prune_dict_ttl(_awaiting_notes_chats, 600)
            _awaiting_notes_chats[(chat_id, thread_id)] = time.time()
            await send_message(client, chat_id, "Напиши вопрос для поиска по <code>./notes</code> следующим сообщением (или сразу <code>/notes вопрос</code>).", thread_id=thread_id)
        elif sub.startswith("cal:") and chat_id:
            days = int(sub.split(":", 1)[1] or "7")
            res = await execute_tool("gcalendar", {"action": "list", "days": days})
            await send_message(client, chat_id, res, thread_id=thread_id, parse_mode="", reply_markup=_build_cal_markup(days))
        elif sub == "rem" and chat_id:
            txt, markup = _build_reminders_view()
            if msg_id and "Напоминания" in (msg.get("text") or ""):
                await edit_message(client, chat_id, msg_id, txt, parse_mode="", reply_markup=markup)
            else:
                await send_message(client, chat_id, txt, thread_id=thread_id, parse_mode="", reply_markup=markup)
        elif sub == "music" and chat_id:
            np = await asyncio.to_thread(apple_music, "now_playing")
            await send_message(client, chat_id, np, thread_id=thread_id, parse_mode="", reply_markup=_build_music_markup())
        elif sub == "model" and chat_id:
            cur = pinned_model or "автокаскад"
            await send_message(
                client,
                chat_id,
                f"Текущий режим: <code>{cur}</code>\nКаскад: " + " → ".join(_get_model_order()),
                thread_id=thread_id,
                reply_markup=_build_model_markup(),
            )
        elif sub == "status" and chat_id:
            res = await _get_server_status_text()
            await send_message(client, chat_id, res, thread_id=thread_id, parse_mode="")
        elif sub == "digest" and chat_id:
            res = await interns_status(True)
            await send_message(client, chat_id, res, thread_id=thread_id, parse_mode="")
        elif sub == "reset" and chat_id:
            save_history(chat_id, thread_id, [])
            await send_message(client, chat_id, "Контекст этой ветки очищен (долгая память сохранена).", thread_id=thread_id, parse_mode="")
        return

    if data_str.startswith("retry:"):
        rid = data_str.split(":", 1)[1]
        item = _pending_retries.pop(rid, None)
        if not item:
            if chat_id and msg_id:
                await edit_message(client, chat_id, msg_id, "Запрос для повтора устарел.", parse_mode="", reply_markup={"inline_keyboard": []})
            return
        if chat_id and msg_id:
            await edit_message(client, chat_id, msg_id, "🔄 Повторяю запрос...", parse_mode="", reply_markup={"inline_keyboard": []})
        history = load_history(chat_id, thread_id)
        reply = await run_agent_turn(client, chat_id, thread_id, item["user_parts"], item["summary"], history)
        await send_message(client, chat_id, reply, thread_id=thread_id)
        return


async def handle_update(client: httpx.AsyncClient, update: dict):
    global pinned_model
    if "callback_query" in update:
        await handle_callback(client, update["callback_query"])
        return
    message = update.get("message") or update.get("edited_message")
    if not message:
        return

    user_id = message.get("from", {}).get("id")
    chat_id = message.get("chat", {}).get("id")
    thread_id = message.get("message_thread_id")

    if user_id != ALLOWED_USER_ID:
        if message.get("chat", {}).get("type") == "private":
            await send_message(client, chat_id, "Доступ закрыт. Это персональный агент.", parse_mode="")
        return

    text = (message.get("text") or message.get("caption") or "").strip()
    voice = message.get("voice") or message.get("audio")
    photos = message.get("photo")

    # Ignore pure service events (e.g. topic created, pinned)
    if not text and not voice and not photos:
        return

    cmd_name, _ = _parse_slash_command(text)
    _, _, cmd_tail = text.partition(" ")
    cmd_tail = cmd_tail.strip()

    _prune_dict_ttl(_pending_gauth_chats, 900)
    _prune_dict_ttl(_awaiting_notes_chats, 600)
    if text and not cmd_name:
        if text.startswith("http://127.0.0.1:8765/") or (chat_id, thread_id) in _pending_gauth_chats:
            _pending_gauth_chats.pop((chat_id, thread_id), None)
            res = await asyncio.to_thread(gsuite.finish_remote_oauth, chat_id, text)
            await send_message(client, chat_id, res, thread_id=thread_id, parse_mode="")
            return
        if (chat_id, thread_id) in _awaiting_notes_chats:
            _awaiting_notes_chats.pop((chat_id, thread_id), None)
            res = await notes_station("ask", query=text)
            await send_message(client, chat_id, res, thread_id=thread_id, parse_mode="")
            return

    if cmd_name in ("/start", "/help", "/menu"):
        forum_hint = ""
        if FORUM_CHAT_ID:
            cid_num = FORUM_CHAT_ID.replace("-100", "")
            forum_hint = f"\n• Форум по таскам (ветки с отдельной памятью): https://t.me/c/{cid_num}/1"
        help_msg = (
            "Привет! Это <b>tonka_agent v4.1</b> (каскад Gemini 4 / 3.8 / 3.5 + ИИ-станция по ./notes + кнопки управления)."
            f"{forum_hint}\n\n"
            "Команды:\n"
            "• <code>/menu</code> — пульт быстрых кнопок\n"
            "• <code>/new название</code> — создать новую ветку-форму под таску\n"
            "• <code>/notes вопрос</code> — запрос в изолированную Docker ИИ-станцию по ./notes со сносками [n]\n"
            "• <code>/model</code> — посмотреть/выбрать модель Gemini\n"
            "• <code>/plugins</code> — список всех подключенных плагинов\n"
            "• <code>/digest</code> — статус доков\n"
            "• <code>/reminders</code> — напоминания и трекеры (с удалением кнопкой)\n"
            "• <code>/gauth</code> — обновить авторизацию Google OAuth прямо из Telegram\n"
            "• <code>/np</code>, <code>/play</code>, <code>/pause</code>, <code>/next</code> — Apple Music\n"
            "• <code>/status</code> — RAM/диск/аптайм\n"
            "• <code>/memory</code> — что я помню | <code>/reset</code> — очистить контекст этой ветки\n"
            "• <code>/sh команда</code> — выполнить в shell (с кнопкой подтверждения)"
        )
        await send_message(client, chat_id, help_msg, thread_id=thread_id, reply_markup=_build_main_menu_markup())
        return

    if cmd_name == "/reset":
        save_history(chat_id, thread_id, [])
        await send_message(client, chat_id, "Контекст этой ветки очищен (долгая память сохранена).", thread_id=thread_id, parse_mode="")
        return

    if cmd_name == "/memory":
        await send_message(client, chat_id, load_memory() or "Память пуста.", thread_id=thread_id, parse_mode="")
        return

    if cmd_name == "/plugins":
        res = await execute_tool("read_skill", {"name": "list"})
        await send_message(client, chat_id, res, thread_id=thread_id, parse_mode="")
        return

    if cmd_name == "/gauth":
        if cmd_tail:
            _pending_gauth_chats.pop((chat_id, thread_id), None)
            res = await asyncio.to_thread(gsuite.finish_remote_oauth, chat_id, cmd_tail)
            await send_message(client, chat_id, res, thread_id=thread_id, parse_mode="")
            return
        auth_url, err = await asyncio.to_thread(gsuite.start_remote_oauth, chat_id)
        if not auth_url:
            await send_message(client, chat_id, f"Не удалось запустить авторизацию: {err}", thread_id=thread_id, parse_mode="")
            return
        _pending_gauth_chats[(chat_id, thread_id)] = time.time()
        await send_message(
            client,
            chat_id,
            "1. Открой ссылку и разреши доступ к Google.\n"
            "2. После редиректа на <code>http://127.0.0.1:8765/?code=...</code> скопируй адрес из браузера и отправь сюда.",
            thread_id=thread_id,
            reply_markup={"inline_keyboard": [[{"text": "🔗 Авторизовать Google", "url": auth_url}]]},
        )
        return

    if cmd_name == "/model":
        if not cmd_tail:
            cur = pinned_model or "автокаскад"
            await send_message(
                client,
                chat_id,
                f"Текущий режим: <code>{cur}</code>\nКаскад: " + " → ".join(_get_model_order()),
                thread_id=thread_id,
                reply_markup=_build_model_markup(),
            )
        elif cmd_tail == "auto":
            pinned_model = None
            await send_message(client, chat_id, "Включен автокаскад: " + " → ".join(DEFAULT_MODELS), thread_id=thread_id, parse_mode="", reply_markup=_build_model_markup())
        else:
            pinned_model = cmd_tail
            await send_message(client, chat_id, f"Приоритетная модель: <code>{pinned_model}</code> (фолбэк сохранен).", thread_id=thread_id, reply_markup=_build_model_markup())
        return

    if cmd_name == "/new" and cmd_tail:
        res = await create_topic(cmd_tail, context={"chat_id": chat_id, "forum_chat_id": FORUM_CHAT_ID or chat_id, "bot_token": BOT_TOKEN})
        await send_message(client, chat_id, res, thread_id=thread_id, parse_mode="")
        return

    if cmd_name == "/notes":
        if not cmd_tail:
            _pending_gauth_chats.pop((chat_id, thread_id), None)
            _awaiting_notes_chats[(chat_id, thread_id)] = time.time()
            await send_message(
                client,
                chat_id,
                "Использование: <code>/notes твой вопрос</code> (или просто напиши вопрос следующим сообщением).",
                thread_id=thread_id,
            )
            return
        res = await notes_station("ask", query=cmd_tail)
        await send_message(client, chat_id, res, thread_id=thread_id, parse_mode="")
        return

    if cmd_name == "/sh" and cmd_tail:
        res = await execute_tool(
            "run_bash",
            {"command": cmd_tail},
            context={"bot_token": BOT_TOKEN, "chat_id": chat_id, "thread_id": thread_id},
        )
        await send_message(client, chat_id, res, thread_id=thread_id, parse_mode="")
        return

    if cmd_name in ("/np", "/music"):
        res = await asyncio.to_thread(apple_music, "now_playing")
        await send_message(client, chat_id, res, thread_id=thread_id, parse_mode="", reply_markup=_build_music_markup())
        return

    if cmd_name == "/pause":
        await asyncio.to_thread(apple_music, "pause")
        await send_message(client, chat_id, "Пауза.", thread_id=thread_id, parse_mode="", reply_markup=_build_music_markup())
        return

    if cmd_name == "/play":
        if not cmd_tail:
            await asyncio.to_thread(apple_music, "play")
            await send_message(client, chat_id, "Играет.", thread_id=thread_id, parse_mode="", reply_markup=_build_music_markup())
        else:
            res = await asyncio.to_thread(apple_music, "play_query", cmd_tail)
            await send_message(client, chat_id, res, thread_id=thread_id, parse_mode="", reply_markup=_build_music_markup())
        return

    if cmd_name == "/next":
        res = await asyncio.to_thread(apple_music, "next")
        await send_message(client, chat_id, res, thread_id=thread_id, parse_mode="", reply_markup=_build_music_markup())
        return

    if cmd_name == "/digest":
        res = await interns_status(True)
        await send_message(client, chat_id, res, thread_id=thread_id, parse_mode="")
        return

    if cmd_name == "/reminders":
        txt, markup = _build_reminders_view()
        await send_message(client, chat_id, txt, thread_id=thread_id, parse_mode="", reply_markup=markup)
        return

    if cmd_name == "/ledger":
        res = storage.query_ledger()
        await send_message(client, chat_id, res, thread_id=thread_id, parse_mode="")
        return

    if cmd_name == "/status":
        msg = await _get_server_status_text()
        await send_message(client, chat_id, msg, thread_id=thread_id, parse_mode="")
        return

    user_parts = []
    summary_parts = []

    if voice:
        dl = await download_telegram_file(client, voice["file_id"])
        if dl:
            raw_bytes, fpath = dl
            mime = voice.get("mime_type") or ("audio/ogg" if fpath.endswith(".oga") else "audio/mpeg")
            user_parts.append({"inlineData": {"mimeType": mime, "data": base64.b64encode(raw_bytes).decode("ascii")}})
            summary_parts.append("[Голосовое сообщение]")
            if not text:
                user_parts.append({"text": "Прослушай голосовое сообщение от пользователя и выполни его запрос или ответь по сути."})
        else:
            await send_message(client, chat_id, "Не удалось скачать голосовое сообщение.", thread_id=thread_id, parse_mode="")
            return

    if photos:
        dl = await download_telegram_file(client, photos[-1]["file_id"])
        if dl:
            raw_bytes, _ = dl
            user_parts.append({"inlineData": {"mimeType": "image/jpeg", "data": base64.b64encode(raw_bytes).decode("ascii")}})
            summary_parts.append("[Изображение]")
            if not text:
                user_parts.append({"text": "Посмотри на изображение от пользователя и помоги по контексту."})

    if text:
        user_parts.append({"text": text})
        summary_parts.append(text)

    if not user_parts:
        return

    history = load_history(chat_id, thread_id)
    history_summary = " ".join(summary_parts)
    logger.info(f"[chat={chat_id}, thread={thread_id}] Request: {history_summary[:120]}")
    reply = await run_agent_turn(client, chat_id, thread_id, user_parts, history_summary, history)
    logger.info(f"[chat={chat_id}, thread={thread_id}] Reply: {reply[:120]}")
    retry_markup = None
    if reply.startswith(("Ошибка API:", "Модель вернула пустой ответ")):
        _prune_dict_ttl(_pending_retries)
        rid = uuid.uuid4().hex[:8]
        _pending_retries[rid] = {"ts": time.time(), "user_parts": user_parts, "summary": history_summary}
        retry_markup = {"inline_keyboard": [[{"text": "🔄 Повторить запрос", "callback_data": f"retry:{rid}"}]]}
    await send_message(client, chat_id, reply, thread_id=thread_id, reply_markup=retry_markup)


async def scheduler_loop(tg_client: httpx.AsyncClient):
    """Background ticker every 20s for proactive reminders and content-change watchers."""
    storage.init_db()
    while True:
        try:
            for r in storage.pop_due_reminders():
                logger.info(f"Firing reminder #{r['id']}: {r['text']}")
                await send_message(
                    tg_client,
                    r["chat_id"],
                    f"⏰ **Напоминание:**\n{r['text']}",
                    thread_id=r.get("thread_id"),
                )

            for w in storage.get_due_watchers():
                kind, target = w["kind"], w["target"]
                content = ""
                if kind == "url":
                    content = await fetch_url(target)
                elif kind == "tg_chat":
                    content = await telegram_read(target, limit=5)
                elif kind == "cmd":
                    content = await asyncio.to_thread(run_bash, target)

                if content and not content.startswith(("Ошибка", "Не найден", "Telegram сессия сейчас занята")):
                    new_hash = hashlib.sha256(content.encode("utf-8", errors="replace")).hexdigest()
                    old_hash = w.get("last_hash") or ""
                    preview = content.strip()[:350]
                    storage.update_watcher_state(w["id"], new_hash, preview)
                    if old_hash and old_hash != new_hash:
                        logger.info(f"Watcher #{w['id']} triggered ({kind}: {target})")
                        await send_message(
                            tg_client,
                            w["chat_id"],
                            f"🔔 **Обновление по трекеру #{w['id']}** (`{kind}`: `{target}`):\n\n{preview}",
                            thread_id=w.get("thread_id"),
                        )
        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.error(f"Scheduler error: {e}")
        await asyncio.sleep(20)


async def _register_bot_commands(client: httpx.AsyncClient) -> None:
    commands = [
        {"command": "menu", "description": "Пульт управления кнопками"},
        {"command": "notes", "description": "Поиск по ./notes со сносками [n]"},
        {"command": "reminders", "description": "Напоминания и трекеры"},
        {"command": "np", "description": "Что играет в Apple Music"},
        {"command": "model", "description": "Выбор модели Gemini"},
        {"command": "gauth", "description": "Обновить Google OAuth из чата"},
        {"command": "status", "description": "Состояние сервера"},
        {"command": "reset", "description": "Очистить контекст ветки"},
    ]
    try:
        await client.post(f"{API_BASE}/setMyCommands", json={"commands": commands}, timeout=10.0)
    except Exception as e:
        logger.warning(f"setMyCommands failed: {type(e).__name__}: {e}")


async def _safe_handle_update(client: httpx.AsyncClient, item: dict) -> None:
    try:
        await handle_update(client, item)
    except Exception as e:
        logger.exception(f"Error handling update: {e}")


async def main():
    logger.info("Starting tonka_agent v4.1 (Full Jarvis + Docker AI Station + TG Buttons)...")
    offset = 0
    async with httpx.AsyncClient(
        transport=httpx.AsyncHTTPTransport(local_address="0.0.0.0"), timeout=45.0
    ) as client:
        await _register_bot_commands(client)
        bg_task = asyncio.create_task(scheduler_loop(client))
        try:
            while True:
                try:
                    resp = await client.get(f"{API_BASE}/getUpdates", params={"offset": offset, "timeout": 25})
                    if resp.status_code == 200:
                        for item in resp.json().get("result", []):
                            offset = item["update_id"] + 1
                            task = asyncio.create_task(_safe_handle_update(client, item))
                            _bg_tasks.add(task)
                            task.add_done_callback(_bg_tasks.discard)
                    else:
                        logger.error(f"getUpdates error: {resp.status_code} - {resp.text[:200]}")
                        await asyncio.sleep(5)
                except asyncio.CancelledError:
                    break
                except Exception as e:
                    logger.error(f"Polling exception: {type(e).__name__}: {e}")
                    await asyncio.sleep(3)
        finally:
            bg_task.cancel()
            for t in list(_bg_tasks):
                t.cancel()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("Stopping bot...")
