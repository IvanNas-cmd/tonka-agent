# tonka_agent v4.0

Автономный персональный AI-агент в Telegram с ReAct-циклом, фоновым планировщиком в SQLite, интеграцией Google Workspace (Drive, Docs, Sheets, Forms, Calendar), Telethon MTProto, разбором медиа и удалённым SSH-мостом к macOS.

## Архитектура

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

## Ключевые возможности

- **ReAct-агент и каскад моделей (`bot.py`)**:
  - Поддержка Telegram Forum Topics (отдельная история диалога на каждую ветку/задачу) и live-обновление шагов выполнения.
  - Каскадное переключение моделей Gemini с маршрутизацией через `GEMINI_PROXY` (HTTP / SOCKS5) и автоматическим фолбэком на OpenRouter / Pollinations.
  - Кнопки подтверждения (`InlineKeyboard`) перед отправкой сообщений от имени пользователя.
- **Google Workspace (`gsuite.py`, `auth_google.py`)**:
  - `gdrive`: поиск/список, папки, перенос, копирование, шаринг (`email` или доступ по ссылке), загрузка/скачивание и экспорт.
  - `gdocs`: создание, чтение (включая таблицы), дописывание, поиск и замена, перезапись.
  - `gsheets`: создание, инспекция вкладок, чтение, запись и добавление строк.
  - `gforms`: создание форм с разными типами вопросов, просмотр структуры и ответов.
  - `gcalendar`: просмотр событий, список календарей, создание, перенос и удаление встреч.
- **Проактивный планировщик и учёт (`storage.py`)**:
  - Напоминания (`+20m`, `08:30`, `daily 08:15`, `weekdays 08:15`, `every 30m`) с безопасным управлением соединениями SQLite.
  - Фоновые трекеры изменений URL, Telegram-чатов и shell-команд.
  - Личная база заметок, идей и трат (`ledger_add` / `ledger_query`).
- **Мультимедиа, поиск и удалённый мост (`tools.py`)**:
  - Расшифровка голосовых сообщений, кружочков, изображений, `.pdf` и `.docx`.
  - Конспектирование видео по ссылкам через `yt-dlp` (субтитры / аудио).
  - Веб-поиск (Bing RSS + DuckDuckGo fallback), чтение публичных Google Docs/Sheets.
  - Опциональный SSH-мост к macOS по Tailscale (`run_mac`, Apple Music, Apple Notes, буфер обмена).

## Быстрый старт

```bash
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt

cp .env.example .env
cp memory.example.md memory.md
# Заполнить TELEGRAM_BOT_TOKEN, GEMINI_API_KEY и ALLOWED_USER_ID в .env

python3 bot.py
```

Для подключения Google Workspace:
1. Включите Drive, Docs, Sheets, Forms и Calendar API в Google Cloud Console и скачайте OAuth Desktop JSON как `google_credentials.json`.
2. Выполните одноразовую авторизацию: `python3 auth_google.py --port 8765`.

Для развёртывания 24/7 на Ubuntu через `systemd` используйте `deploy/install_ubuntu.sh`.
