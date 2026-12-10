#!/usr/bin/env python3
"""End-to-end stdio MCP client test for station/mcp_notes_server.py."""

import asyncio
import json
import os
import sys
import unittest
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

STATION_DIR = Path(__file__).resolve().parent.parent
NOTES_DIR = STATION_DIR.parent / "notes"


class TestNotesMCP(unittest.TestCase):
    def test_mcp_list_search_read_and_block(self):
        async def _run():
            env = dict(os.environ)
            env["NOTES_DIR"] = str(NOTES_DIR)
            env.pop("GEMINI_API_KEY", None)
            params = StdioServerParameters(
                command=sys.executable,
                args=[str(STATION_DIR / "mcp_notes_server.py")],
                env=env,
            )
            async with stdio_client(params) as (read_stream, write_stream):
                async with ClientSession(read_stream, write_stream) as session:
                    await session.initialize()

                    tools_resp = await session.list_tools()
                    names = {t.name for t in tools_resp.tools}
                    self.assertEqual(names, {"search_notes", "read_note"})

                    s_res = await session.call_tool("search_notes", {"query": "allowlist egress proxy", "top_k": 3})
                    s_data = json.loads(s_res.content[0].text)
                    self.assertTrue(s_data["ok"])
                    self.assertGreaterEqual(s_data["count"], 1)
                    self.assertEqual(s_data["results"][0]["file"], "notes/architecture.md")

                    r_res = await session.call_tool("read_note", {"path": "notes/architecture.md", "start_line": 1, "end_line": 10})
                    r_data = json.loads(r_res.content[0].text)
                    self.assertTrue(r_data["ok"])
                    self.assertIn("read_only: true", r_data["content"])

                    b_res = await session.call_tool("read_note", {"path": "../.env"})
                    b_data = json.loads(b_res.content[0].text)
                    self.assertFalse(b_data["ok"])
                    self.assertIn("BLOCKED", b_data["error"])

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main(verbosity=2)
