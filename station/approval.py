#!/usr/bin/env python3
"""
Outbound-action human-in-the-loop approval gate for tonka_agent (Step 6).
Any mutating or outbound tool action creates a TTL-bounded pending request
and sends Telegram inline buttons [✅ Подтвердить] / [❌ Отклонить].
Nothing executes until the allowed user taps Approve.
"""

from __future__ import annotations

import json
import os
import time
import uuid
from pathlib import Path
from typing import Any

import httpx

DEFAULT_TTL_SEC = 900  # 15 minutes

# Mutating / outbound actions per tool name (read-only operations execute immediately)
_MUTATING_ACTIONS: dict[str, set[str]] = {
    "gdrive": {"mkdir", "rename", "copy", "move", "share", "upload", "delete"},
    "gdocs": {"create", "append", "replace", "overwrite"},
    "gsheets": {"create", "write", "append", "clear"},
    "gforms": {"create"},
    "gcalendar": {"create", "update", "delete"},
}

_ALWAYS_CONFIRM_TOOLS = {"write_file", "run_bash", "run_mac"}


def needs_approval(tool_name: str, args: dict[str, Any] | None) -> tuple[bool, str]:
    """Return (requires_button, short_human_summary) for a tool call."""
    args = args or {}
    tname = (tool_name or "").strip()

    if tname in _MUTATING_ACTIONS:
        action = str(args.get("action", "")).strip().lower()
        if action in _MUTATING_ACTIONS[tname]:
            detail = (
                args.get("summary")
                or args.get("title")
                or args.get("name")
                or args.get("email")
                or args.get("doc_id")
                or args.get("spreadsheet_id")
                or args.get("file_id")
                or args.get("event_id")
                or ""
            )
            detail_s = f" ({str(detail)[:80]})" if detail else ""
            return True, f"{tname}.{action}{detail_s}"
        return False, ""

    if tname == "write_file":
        path = str(args.get("path", ""))[:100]
        mode = "дозапись" if args.get("append") else "запись"
        return True, f"write_file ({mode}): {path}"

    if tname in ("run_bash", "run_mac"):
        cmd = str(args.get("command", ""))[:140]
        return True, f"{tname}: `{cmd}`"

    return False, ""


class ApprovalStore:
    def __init__(self, path: str | Path, ttl_sec: int = DEFAULT_TTL_SEC) -> None:
        self.path = Path(path)
        self.ttl_sec = ttl_sec

    def _load(self) -> dict[str, dict[str, Any]]:
        if not self.path.is_file():
            return {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
        return {}

    def _save(self, data: dict[str, dict[str, Any]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.path)

    def _prune_expired(self, data: dict[str, dict[str, Any]], now: float) -> dict[str, dict[str, Any]]:
        return {k: v for k, v in data.items() if float(v.get("expires_at", 0)) > now}

    def create(
        self,
        tool_name: str,
        args: dict[str, Any],
        summary: str,
        context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        now = time.time()
        data = self._prune_expired(self._load(), now)
        action_id = uuid.uuid4().hex[:10]
        ctx = context or {}
        record = {
            "id": action_id,
            "tool": tool_name,
            "args": args,
            "summary": summary,
            "created_at": now,
            "expires_at": now + self.ttl_sec,
            "origin_chat_id": ctx.get("chat_id"),
            "origin_thread_id": ctx.get("thread_id"),
        }
        data[action_id] = record
        self._save(data)
        return record

    def pop_for_execution(self, action_id: str) -> tuple[dict[str, Any] | None, str]:
        now = time.time()
        data = self._load()
        item = data.pop(action_id, None)
        data = self._prune_expired(data, now)
        self._save(data)
        if not item:
            return None, "Запрос уже обработан или не найден."
        if float(item.get("expires_at", 0)) <= now:
            return None, "Срок действия кнопки истёк (15 мин). Повтори запрос."
        return item, ""

    def cancel(self, action_id: str) -> str:
        now = time.time()
        data = self._load()
        item = data.pop(action_id, None)
        data = self._prune_expired(data, now)
        self._save(data)
        if not item:
            return "Запрос уже отменён или удалён."
        return f"Отклонено: {item.get('summary', item.get('tool', action_id))}."


async def send_approval_prompt(
    record: dict[str, Any],
    bot_token: str,
    chat_id: int | str,
    thread_id: int | None = None,
) -> tuple[bool, str]:
    """Send inline confirmation buttons to Telegram for a pending outbound action."""
    if not bot_token or not chat_id:
        return False, "Нет контекста Telegram чата для показа кнопки подтверждения."

    action_id = record["id"]
    summary = record["summary"]
    args_preview = json.dumps(record.get("args", {}), ensure_ascii=False)
    if len(args_preview) > 350:
        args_preview = args_preview[:350] + "..."

    text = (
        f"Подтвердить внешнее действие?\n\n"
        f"Действие: {summary}\n"
        f"Параметры: {args_preview}\n"
        f"ID: {action_id} (действует 15 мин)"
    )
    payload: dict[str, Any] = {
        "chat_id": int(chat_id),
        "text": text,
        "reply_markup": {
            "inline_keyboard": [
                [
                    {"text": "✅ Подтвердить", "callback_data": f"act_ok:{action_id}"},
                    {"text": "❌ Отклонить", "callback_data": f"act_no:{action_id}"},
                ]
            ]
        },
    }
    if thread_id:
        payload["message_thread_id"] = int(thread_id)

    async with httpx.AsyncClient(
        transport=httpx.AsyncHTTPTransport(local_address="0.0.0.0"), timeout=15.0
    ) as client:
        r = await client.post(f"https://api.telegram.org/bot{bot_token}/sendMessage", json=payload)
        if r.status_code != 200:
            return False, f"Ошибка Telegram API при показе кнопки: {r.text[:200]}"
    return True, f"Ожидаю подтверждения кнопкой в Telegram (id={action_id}): {summary}"
