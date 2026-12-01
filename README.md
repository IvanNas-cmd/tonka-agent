# tonka_agent v4.0

24/7 autonomous Telegram AI assistant powered by a 30-tool ReAct loop, SQLite background scheduler, Google Workspace integrations, Telethon MTProto, media transcription, and an optional Tailscale SSH bridge to macOS.

## Architecture

```mermaid
flowchart LR
    TG["Telegram Bot API (polling + Forum Topics)"] --> BOT["bot.py (ReAct loop + Model Cascade)"]
    BOT --> LLM["Gemini API (via GEMINI_PROXY) / OpenRouter / Pollinations"]
    BOT --> DB["storage.py (SQLite: reminders, watchers, ledger)"]
    BOT --> TOOLS["tools.py (30 tool declarations)"]
    TOOLS --> GSUITE["gsuite.py (Drive, Docs, Sheets, Forms, Calendar)"]
    TOOLS --> MTPROTO["Telethon MTProto (chats, global search, voice/media)"]
    TOOLS --> WEB["Bing RSS search, URL/Doc fetch, yt-dlp video/audio"]
    TOOLS --> MAC["SSH over Tailscale -> macOS (Apple Music, Notes, screen)"]
```

## Features

- **ReAct Loop & Model Cascade (`bot.py`)**:
  - Telegram Forum Topics support with isolated per-thread conversation history and live step status updates.
  - Multi-model Gemini cascade routed via optional `GEMINI_PROXY` (`HTTP` / `SOCKS5`) with OpenRouter / Pollinations fallback.
  - Inline confirmation buttons before sending outbound Telegram messages on the user's behalf.
- **Google Workspace (`gsuite.py`, `auth_google.py`)**:
  - `gdrive`: list, search, metadata, folders, move, copy, share (`email` or public link), upload/download and export.
  - `gdocs`: create, read (including tables), append, find-and-replace, overwrite.
  - `gsheets`: create, inspect tabs, read ranges, write/append rows, clear.
  - `gforms`: create forms with typed questions, inspect structure, fetch responses.
  - `gcalendar`: list calendars and upcoming events, create, update, and delete events (`Europe/Minsk` by default).
- **Proactive Scheduler & Personal DB (`storage.py`)**:
  - One-shot and recurring reminders (`+20m`, `08:30`, `daily 08:15`, `weekdays 08:15`, `every 30m`) with leak-free SQLite connection context management.
  - Background watchers for web URLs, Telegram chats, and shell command outputs.
  - Personal SQLite ledger (`ledger_add` / `ledger_query`) for notes, ideas, and expenses.
- **Media, Search & macOS Bridge (`tools.py`)**:
  - Transcription and analysis for voice notes, video notes, images, `.pdf`, and `.docx` files.
  - Video summarization via `yt-dlp` (captions or audio fallback).
  - Web search (Bing RSS with DuckDuckGo fallback) and public Google Docs/Sheets text fetching.
  - Optional Tailscale SSH bridge to macOS (`run_mac`, Apple Music playback, Apple Notes, clipboard/screen peek).

## Quick Start

```bash
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt

cp .env.example .env
cp memory.example.md memory.md
# Set TELEGRAM_BOT_TOKEN, GEMINI_API_KEY, and ALLOWED_USER_ID in .env

python3 bot.py
```

To enable Google Workspace tools:
1. Enable Drive, Docs, Sheets, Forms, and Calendar APIs in Google Cloud Console and save the OAuth Desktop client JSON as `google_credentials.json`.
2. Run one-time authorization: `python3 auth_google.py --port 8765`.

For 24/7 Ubuntu server deployment with `systemd`, see `deploy/install_ubuntu.sh`.
