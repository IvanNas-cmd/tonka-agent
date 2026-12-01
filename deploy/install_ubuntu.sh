#!/usr/bin/env bash
set -euo pipefail

# Installer for tonka_agent on home Ubuntu monoblock (24/7 host).
APP_DIR="$HOME/tonka_agent"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC_DIR="$(dirname "$SCRIPT_DIR")"

echo "==> 1. Установка системных пакетов (нужен sudo)"
sudo apt-get update -y
sudo apt-get install -y python3-venv python3-pip ffmpeg sqlite3 curl openssh-client

echo "==> 2. Копирование файлов агента в $APP_DIR"
mkdir -p "$APP_DIR/histories" "$APP_DIR/logs" "$APP_DIR/plugins"
cp "$SRC_DIR/bot.py" "$SRC_DIR/tools.py" "$SRC_DIR/storage.py" "$SRC_DIR/memory.md" "$APP_DIR/"
if [ -f "$SRC_DIR/.env" ]; then
    cp "$SRC_DIR/.env" "$APP_DIR/.env"
    chmod 600 "$APP_DIR/.env"
fi

echo "==> 3. Настройка Python venv"
python3 -m venv "$APP_DIR/venv"
"$APP_DIR/venv/bin/pip" install --upgrade pip
"$APP_DIR/venv/bin/pip" install httpx telethon python-dotenv yt-dlp pypdf python-docx

echo "==> 4. Конфигурация путей Linux в $APP_DIR/.env"
grep -v -E "^(LOG_DIR|VENV_PYTHON|TG_SESSION|WATCHER_STATE|WATCHER_SCRIPT|PLUGINS_DIR)=" "$APP_DIR/.env" > "$APP_DIR/.env.tmp" || true
cat >> "$APP_DIR/.env.tmp" <<EOF
LOG_DIR=$APP_DIR/logs
VENV_PYTHON=$APP_DIR/venv/bin/python3
TG_SESSION=$APP_DIR/tg_session
WATCHER_STATE=$APP_DIR/intern_watcher_state.json
WATCHER_SCRIPT=$APP_DIR/intern_watcher.py
PLUGINS_DIR=$APP_DIR/plugins
EOF
mv "$APP_DIR/.env.tmp" "$APP_DIR/.env"
chmod 600 "$APP_DIR/.env"

echo ""
echo "==> 5. Авторизация отдельной Telegram-сессии для моноблока"
echo "    (введи номер телефона и код из Telegram — это создаст $APP_DIR/tg_session.session)"
"$APP_DIR/venv/bin/python3" - <<'PY'
import os, asyncio
from telethon import TelegramClient
from dotenv import load_dotenv
load_dotenv(os.path.expanduser("~/tonka_agent/.env"))
api_id = int(os.environ.get("TG_API_ID", "0"))
api_hash = os.environ.get("TG_API_HASH", "")
if not api_id or not api_hash:
    raise SystemExit("Укажи TG_API_ID и TG_API_HASH в .env перед авторизацией Telethon.")
sess = os.environ["TG_SESSION"]
async def main():
    c = TelegramClient(sess, api_id, api_hash)
    await c.start()
    me = await c.get_me()
    print(f"Авторизовано как {me.first_name} (@{me.username})")
    await c.disconnect()
asyncio.run(main())
PY

echo ""
read -r -p "Отключить уход моноблока в сон (24/7 режим)? [y/N]: " disable_sleep
if [[ "${disable_sleep,,}" == "y" ]]; then
    sudo systemctl mask sleep.target suspend.target hibernate.target hybrid-sleep.target
    echo "Сон отключен."
fi

echo ""
read -r -p "Установить Tailscale для связки с MacBook (Apple Music и файлы)? [y/N]: " inst_ts
if [[ "${inst_ts,,}" == "y" ]]; then
    curl -fsSL https://tailscale.com/install.sh | sh
    sudo tailscale up
    echo "Если уже настроил SSH на MacBook, пропиши в $APP_DIR/.env строку: MAC_SSH_HOST=<user>@<IP_мака_в_Tailscale>"
fi

echo ""
echo "==> 6. Регистрация systemd-сервиса (автозапуск 24/7)"
sudo tee /etc/systemd/system/tonka-agent.service > /dev/null <<EOF
[Unit]
Description=Tonka Personal AI Agent
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=$USER
WorkingDirectory=$APP_DIR
ExecStart=$APP_DIR/venv/bin/python3 $APP_DIR/bot.py
Restart=always
RestartSec=5
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable --now tonka-agent.service

echo ""
echo "Готово! Статус сервиса:"
sudo systemctl status tonka-agent.service --no-pager | head -n 12
echo ""
echo "Важно: не забудь отключить бота на MacBook (launchctl unload ~/Library/LaunchAgents/com.tonkaland.agent.plist), чтобы два экземпляра не читали одного бота одновременно!"
