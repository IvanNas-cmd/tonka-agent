#!/usr/bin/env python3
"""
MCP server exposing strict read-only `search_notes` and `read_note` tools over ./notes.
All paths and queries are guarded by station/guard.py.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

try:
    from mcp.server.mcpserver import MCPServer as _MCPServer
except ImportError:
    from mcp.server.fastmcp import FastMCP as _MCPServer

import guard
from rag import HybridNotesRAG

NOTES_DIR = Path(os.environ.get("NOTES_DIR", str(Path(__file__).resolve().parent.parent / "notes"))).resolve()
AGENTS_PATH = Path(os.environ.get("AGENTS_PATH", str(Path(__file__).resolve().parent / "AGENTS.md")))

_rag = HybridNotesRAG(
    notes_dir=NOTES_DIR,
    agents_path=AGENTS_PATH,
    gemini_api_key=os.environ.get("GEMINI_API_KEY", ""),
    embed_model=os.environ.get("STATION_EMBED_MODEL", "gemini-embedding-001"),
    chat_model=os.environ.get("STATION_MODEL", "gemini-2.5-flash"),
)

mcp = _MCPServer("tonka-notes")


@mcp.tool()
def search_notes(query: str, top_k: int = 5) -> str:
    """Гибридный поиск (BM25 + векторный RRF) по заметкам в ./notes."""
    dec = guard.check_secret_text(query)
    if not dec.allowed:
        return json.dumps({"ok": False, "error": f"BLOCKED [{dec.rule}]: {dec.reason}"}, ensure_ascii=False)

    hits = _rag.search(query, top_k=top_k)
    items = [
        {
            "footnote": f"[{h.rank}]",
            "file": f"notes/{h.chunk.rel_path}",
            "lines": f"L{h.chunk.start_line}-L{h.chunk.end_line}",
            "heading": h.chunk.heading,
            "rrf_score": h.rrf_score,
            "bm25_rank": h.bm25_rank,
            "vec_rank": h.vec_rank,
            "snippet": guard.redact_secrets(h.chunk.text),
        }
        for h in hits
    ]
    return json.dumps(
        {
            "ok": True,
            "query": query,
            "vector_backend": _rag.vector_backend,
            "count": len(items),
            "results": items,
        },
        ensure_ascii=False,
        indent=2,
    )


@mcp.tool()
def read_note(path: str, start_line: int = 1, end_line: int = 200) -> str:
    """Безопасное чтение файла строго внутри ./notes (блокирует .., симлинки наружу, .env и ключи)."""
    # Strip optional leading "notes/" prefix if caller passed citation form
    clean = (path or "").strip()
    if clean.startswith("notes/"):
        clean = clean[len("notes/") :]
    res = _rag.read_note(clean, start_line=start_line, end_line=end_line)
    return json.dumps(res, ensure_ascii=False, indent=2)


if __name__ == "__main__":
    mcp.run(transport="stdio")
