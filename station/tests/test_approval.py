#!/usr/bin/env python3
"""Unit tests for station/approval.py (Step 6 verification)."""

import sys
import tempfile
import time
import unittest
from pathlib import Path

STATION_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(STATION_DIR))

import approval  # noqa: E402


class TestApprovalGate(unittest.TestCase):
    def test_readonly_tools_skip_approval(self):
        for tool, args in (
            ("gdrive", {"action": "list"}),
            ("gdocs", {"action": "read", "doc_id": "abc"}),
            ("gcalendar", {"action": "list"}),
            ("notes_station", {"question": "расписание"}),
            ("read_file", {"path": "notes/bgu_schedule.md"}),
        ):
            req, _ = approval.needs_approval(tool, args)
            self.assertFalse(req, f"Should not require approval: {tool} {args}")

    def test_outbound_and_mutating_tools_require_approval(self):
        for tool, args in (
            ("gdrive", {"action": "share", "email": "a@b.com"}),
            ("gdocs", {"action": "append", "doc_id": "abc", "text": "hi"}),
            ("gsheets", {"action": "write", "spreadsheet_id": "s1"}),
            ("gcalendar", {"action": "create", "summary": "Встреча"}),
            ("write_file", {"path": "/tmp/a.txt", "content": "hi"}),
            ("run_bash", {"command": "echo hi"}),
            ("run_mac", {"command": "ls"}),
        ):
            req, summary = approval.needs_approval(tool, args)
            self.assertTrue(req, f"Should require approval: {tool} {args}")
            self.assertTrue(summary)

    def test_single_use_approve_and_reject_and_ttl(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = approval.ApprovalStore(Path(tmp) / "pending.json", ttl_sec=60)
            rec = store.create("gcalendar", {"action": "create", "summary": "Тест"}, "gcalendar.create (Тест)")

            # First pop succeeds
            item, err = store.pop_for_execution(rec["id"])
            self.assertIsNotNone(item)
            self.assertEqual(err, "")
            self.assertEqual(item["tool"], "gcalendar")

            # Replay pop fails (single-use)
            item2, err2 = store.pop_for_execution(rec["id"])
            self.assertIsNone(item2)
            self.assertIn("уже обработан", err2)

            # Reject flow
            rec_rej = store.create("write_file", {"path": "a.txt", "content": "x"}, "write_file: a.txt")
            msg = store.cancel(rec_rej["id"])
            self.assertIn("Отклонено", msg)
            item_after_cancel, _ = store.pop_for_execution(rec_rej["id"])
            self.assertIsNone(item_after_cancel)

            # Expired TTL fails
            short_store = approval.ApprovalStore(Path(tmp) / "pending_exp.json", ttl_sec=0)
            rec_exp = short_store.create("run_bash", {"command": "ls"}, "run_bash: ls")
            time.sleep(0.02)
            item_exp, err_exp = short_store.pop_for_execution(rec_exp["id"])
            self.assertIsNone(item_exp)
            self.assertIn("истёк", err_exp)


if __name__ == "__main__":
    unittest.main(verbosity=2)
