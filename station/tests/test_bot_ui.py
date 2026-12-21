#!/usr/bin/env python3
"""Unit tests for public bot.py bugfixes, Telegram inline buttons, and remote OAuth."""

import asyncio
import logging
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path

AGENT_DIR = Path(__file__).resolve().parent.parent.parent
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))

os.environ.setdefault("TELEGRAM_BOT_TOKEN", "000000000:dummy_test_token_for_unit_tests_only")
os.environ.setdefault("GEMINI_API_KEY", "dummy_key_for_unit_tests_only")

if "gsuite" not in sys.modules:
    try:
        import gsuite  # noqa: F401
    except ModuleNotFoundError:
        fake_gsuite = types.ModuleType("gsuite")
        fake_gsuite.extract_oauth_code = lambda s: (
            s.split("code=", 1)[1].split("&", 1)[0] if "code=" in s else s.strip()
        )
        fake_gsuite.start_remote_oauth = lambda chat_id=0: ("https://accounts.google.com/o/oauth2/auth?dummy=1", "")
        fake_gsuite.finish_remote_oauth = lambda chat_id, code_or_url: "Google OAuth обновлён и сохранён!"
        fake_gsuite.gcalendar = lambda *a, **kw: "mock_calendar"
        fake_gsuite.gdrive = lambda *a, **kw: "mock_drive"
        fake_gsuite.gdocs = lambda *a, **kw: "mock_docs"
        fake_gsuite.gsheets = lambda *a, **kw: "mock_sheets"
        fake_gsuite.gforms = lambda *a, **kw: "mock_forms"
        sys.modules["gsuite"] = fake_gsuite

import bot  # noqa: E402
import storage  # noqa: E402


class _FakeResponse:
    def __init__(self, status_code: int = 200, payload: dict | None = None):
        self.status_code = status_code
        self._payload = payload or {"ok": True, "result": {"message_id": 42}}
        self.text = ""

    def json(self) -> dict:
        return self._payload


class _FakeClient:
    def __init__(self):
        self.calls: list[tuple[str, dict]] = []

    async def post(self, url: str, json: dict | None = None, timeout: float | None = None):
        self.calls.append((url, json or {}))
        return _FakeResponse()


class TestPublicBotUI(unittest.TestCase):
    def setUp(self):
        self._orig_allowed = bot.ALLOWED_USER_ID
        self._orig_pinned = bot.pinned_model
        self._orig_db = storage.DB_PATH
        bot.ALLOWED_USER_ID = 123456
        bot.pinned_model = None
        bot._pending_gauth_chats.clear()
        bot._awaiting_notes_chats.clear()
        self.tmp = tempfile.TemporaryDirectory()
        storage.DB_PATH = str(Path(self.tmp.name) / "test.db")
        storage.init_db()

    def tearDown(self):
        bot.ALLOWED_USER_ID = self._orig_allowed
        bot.pinned_model = self._orig_pinned
        storage.DB_PATH = self._orig_db
        self.tmp.cleanup()

    def test_parse_slash_command_preserves_at(self):
        self.assertEqual(
            bot._parse_slash_command("/notes@mybot check @channel"),
            ("/notes", "/notes check @channel"),
        )

    def test_httpx_logger_silenced(self):
        self.assertGreaterEqual(logging.getLogger("httpx").level, logging.WARNING)
        self.assertGreaterEqual(logging.getLogger("httpcore").level, logging.WARNING)

    def test_model_and_reminders_callbacks(self):
        client = _FakeClient()
        asyncio.run(
            bot.handle_callback(
                client,
                {
                    "id": "cb1",
                    "from": {"id": 123456},
                    "data": "setmodel:gemini-3.8-flash",
                    "message": {"chat": {"id": 123456}, "message_id": 10},
                },
            )
        )
        self.assertEqual(bot.pinned_model, "gemini-3.8-flash")

        storage.add_reminder(123456, None, "Test reminder", "+2h")
        asyncio.run(
            bot.handle_callback(
                client,
                {
                    "id": "cb2",
                    "from": {"id": 123456},
                    "data": "del_rem:1",
                    "message": {"chat": {"id": 123456}, "message_id": 11},
                },
            )
        )
        self.assertEqual(storage.list_active_reminders(), [])

    def test_gauth_remote_flow(self):
        client = _FakeClient()
        orig_start = bot.gsuite.start_remote_oauth
        orig_finish = bot.gsuite.finish_remote_oauth
        bot.gsuite.start_remote_oauth = lambda chat_id=0: ("https://accounts.google.com/o/oauth2/auth?dummy=1", "")
        bot.gsuite.finish_remote_oauth = lambda chat_id, code_or_url: "Google OAuth обновлён и сохранён!"
        try:
            asyncio.run(
                bot.handle_update(
                    client,
                    {
                        "message": {
                            "from": {"id": 123456},
                            "chat": {"id": 123456, "type": "private"},
                            "text": "/gauth",
                        }
                    },
                )
            )
            self.assertIn((123456, None), bot._pending_gauth_chats)
            asyncio.run(
                bot.handle_update(
                    client,
                    {
                        "message": {
                            "from": {"id": 123456},
                            "chat": {"id": 123456, "type": "private"},
                            "text": "http://127.0.0.1:8765/?code=4/sample",
                        }
                    },
                )
            )
        finally:
            bot.gsuite.start_remote_oauth = orig_start
            bot.gsuite.finish_remote_oauth = orig_finish
        self.assertNotIn((123456, None), bot._pending_gauth_chats)


if __name__ == "__main__":
    unittest.main(verbosity=2)
