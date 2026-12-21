# tonka_agent v4.1

24/7 autonomous Telegram AI assistant powered by a ReAct loop, an isolated read-only Docker AI Station (hybrid RAG + MCP over `./notes`), security guard hooks, human-in-the-loop Telegram approval buttons for outbound actions, SQLite background scheduler, Google Workspace integrations, Telethon MTProto, and an optional Tailscale SSH bridge to macOS.

## Architecture

```mermaid
flowchart LR
    TG["Telegram Bot API (polling + Forum Topics)"] --> BOT["bot.py (ReAct loop + Model Cascade)"]
    BOT --> GUARD["station/guard.py + station/approval.py (hooks & confirm buttons)"]
    GUARD --> STATION["Docker AI Station (read-only, non-root, ./notes:ro, Hybrid RAG + MCP)"]
    STATION --> PROXY["Docker egress-proxy (allowlist: model API only)"]
    BOT --> LLM["Gemini API (via GEMINI_PROXY) / OpenRouter / Pollinations"]
    BOT --> DB["storage.py (SQLite: reminders, watchers, ledger)"]
    BOT --> TOOLS["tools.py (31 tool declarations)"]
    TOOLS --> GSUITE["gsuite.py (Drive, Docs, Sheets, Forms, Calendar)"]
    TOOLS --> MTPROTO["Telethon MTProto (chats, global search, voice/media)"]
    TOOLS --> WEB["Bing RSS search, URL/Doc fetch, yt-dlp video/audio"]
    TOOLS --> MAC["SSH over Tailscale -> macOS (Apple Music, Notes, screen)"]
```

## Features

- **Isolated Personal AI Station (`station/`, `notes/`)**:
  - **Hardened Docker Sandbox (`station/Dockerfile`, `station/docker-compose.yml`)**: `read_only: true`, non-root (`10001:10001`), `cap_drop: ALL`, `no-new-privileges:true`, mounting **only** `./notes:/data/notes:ro`.
  - **Allowlist Egress Proxy (`station/egress_proxy.py`)**: the station runs on an `internal: true` Docker network with outbound access restricted strictly to the model API host (`generativelanguage.googleapis.com:443`), with optional upstream `GEMINI_PROXY` chaining.
  - **Strict Grounding (`station/AGENTS.md`)**: every claim must cite a file in `./notes` with `[n]` footnotes; if data is missing, the station explicitly says so.
  - **Security Guard Hook (`station/guard.py`)**: blocks `.env`, private keys/credentials/sessions, secret exfiltration, and `rm -rf` variants inside `tonka_agent`, the station, MCP, and standalone `--hook` (`PreToolUse`) mode.
  - **MCP Server (`station/mcp_notes_server.py`)**: stdio MCP tools `search_notes` and `read_note` strictly confined to `./notes` (compatible with `mcp` 1.x and 2.x).
  - **Hybrid RAG (`station/rag.py`)**: in-memory SQLite FTS5 (BM25) + Gemini Embeddings cosine similarity (with offline fallback) merged via Reciprocal Rank Fusion (RRF), answering with verified `[n]` footnotes.
  - **Telegram Entry & Outbound Approval Gate (`station/approval.py`)**: `/notes <question>` and `notes_station` tool for querying `./notes`; every outbound/mutating action (`telegram_send`, Google Workspace writes/shares, `write_file`, `run_bash`, `run_mac`) requires tapping inline `[✅ Подтвердить]` / `[❌ Отклонить]` buttons in Telegram (15-min TTL, single-use).

- **ReAct Loop & Model Cascade (`bot.py`)**:
  - Telegram Forum Topics support with isolated per-thread conversation history, concurrent update dispatch, and live step status updates.
  - Native Telegram command menu (`setMyCommands`) plus inline buttons for `/menu`, `/model` switching, `/reminders` deletion, `/np` music controls, `/cal` ranges, and `Retry` on API errors.
  - Multi-model Gemini cascade routed via optional `GEMINI_PROXY` (`HTTP` / `SOCKS5`) with OpenRouter / Pollinations fallback.
  - Rotating log files (`RotatingFileHandler`) with `httpx`/`httpcore` silenced so bot tokens and API keys are never written to logs.
  - Remote Google OAuth re-authorization straight from Telegram (`/gauth`).
  - Inline confirmation buttons before sending outbound Telegram messages or running mutating/host actions.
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

For 24/7 Ubuntu server deployment with `systemd`, see `deploy/install_ubuntu.sh` and `station/deploy_ubuntu.sh`.

### Running the Isolated Docker AI Station

```bash
cd station
docker compose --env-file ../.env up -d --build
curl http://127.0.0.1:8787/health
```

Run tests:

```bash
python3 -m unittest discover -s station/tests -v
```
