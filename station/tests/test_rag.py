#!/usr/bin/env python3
"""Unit tests for station/rag.py using public sample notes."""

import asyncio
import sys
import unittest
from pathlib import Path

STATION_DIR = Path(__file__).resolve().parent.parent
NOTES_DIR = STATION_DIR.parent / "notes"
sys.path.insert(0, str(STATION_DIR))

import rag  # noqa: E402


class TestHybridRAG(unittest.TestCase):
    def setUp(self):
        self.engine = rag.HybridNotesRAG(notes_dir=NOTES_DIR, agents_path=STATION_DIR / "AGENTS.md")

    def test_lexical_bm25_hit(self):
        hits = self.engine.search("Reciprocal Rank Fusion FTS5", top_k=3)
        self.assertTrue(hits)
        self.assertEqual(hits[0].chunk.rel_path, "welcome.md")
        self.assertIsNotNone(hits[0].bm25_rank)

    def test_vector_hit_on_architecture(self):
        hits = self.engine.search("sandbox allowlist egress proxy", top_k=3)
        self.assertTrue(hits)
        self.assertEqual(hits[0].chunk.rel_path, "architecture.md")
        self.assertIsNotNone(hits[0].vec_rank)

    def test_missing_topic_returns_honest_no_data(self):
        res = asyncio.run(self.engine.answer("What is my Wi-Fi password and the capital of Antarctica?"))
        self.assertEqual(res["answer"], rag.NO_DATA_REPLY)
        self.assertEqual(res["sources"], [])

    def test_grounded_answer_includes_footnotes_and_sources(self):
        res = asyncio.run(self.engine.answer("When is deep engineering work scheduled?"))
        self.assertIn("[1]", res["answer"])
        self.assertIn("Источники:", res["answer"])
        self.assertIn("notes/welcome.md", res["answer"])
        self.assertTrue(res["sources"])

    def test_read_note_blocks_traversal_and_env(self):
        r1 = self.engine.read_note("../.env")
        self.assertFalse(r1["ok"])
        self.assertIn("BLOCKED", r1["error"])

        r2 = self.engine.read_note("welcome.md", 1, 6)
        self.assertTrue(r2["ok"])
        self.assertIn("read-only", r2["content"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
