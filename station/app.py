#!/usr/bin/env python3
"""
HTTP API server for the isolated AI Station container.
Serves /health, /ask, /search, /read strictly over ./notes with AGENTS.md and guard.py.
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import guard
from rag import HybridNotesRAG

NOTES_DIR = Path(os.environ.get("NOTES_DIR", "/data/notes")).resolve()
AGENTS_PATH = Path(os.environ.get("AGENTS_PATH", "/app/AGENTS.md"))
AUTH_TOKEN = os.environ.get("STATION_AUTH_TOKEN", "").strip()
LISTEN_HOST = os.environ.get("STATION_HOST", "0.0.0.0")
LISTEN_PORT = int(os.environ.get("STATION_PORT", "8787"))

ENGINE = HybridNotesRAG(
    notes_dir=NOTES_DIR,
    agents_path=AGENTS_PATH,
    gemini_api_key=os.environ.get("GEMINI_API_KEY", ""),
    embed_model=os.environ.get("STATION_EMBED_MODEL", "gemini-embedding-001"),
    chat_model=os.environ.get("STATION_MODEL", "gemini-2.5-flash"),
)


class StationHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args: Any) -> None:
        print(f"[station] {self.address_string()} {fmt % args}", flush=True)

    def _send_json(self, code: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _check_auth(self) -> bool:
        if not AUTH_TOKEN:
            return True
        hdr = self.headers.get("Authorization", "")
        if hdr == f"Bearer {AUTH_TOKEN}":
            return True
        self._send_json(401, {"ok": False, "error": "Unauthorized"})
        return False

    def _read_body(self) -> dict[str, Any] | None:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if length <= 0 or length > 262144:
            self._send_json(400, {"ok": False, "error": "Invalid body length"})
            return None
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
            if not isinstance(data, dict):
                raise ValueError("JSON body must be an object")
            return data
        except Exception as exc:
            self._send_json(400, {"ok": False, "error": f"Invalid JSON: {exc}"})
            return None

    def do_GET(self) -> None:
        if self.path == "/health":
            chunks = ENGINE.ensure_index()
            self._send_json(
                200,
                {
                    "ok": True,
                    "uid": os.getuid(),
                    "notes_dir": str(NOTES_DIR),
                    "chunks": chunks,
                    "vector_backend": ENGINE.vector_backend,
                    "agents_loaded": AGENTS_PATH.is_file(),
                },
            )
            return
        self._send_json(404, {"ok": False, "error": "Not found"})

    def do_POST(self) -> None:
        if not self._check_auth():
            return
        body = self._read_body()
        if body is None:
            return

        if self.path == "/ask":
            q = str(body.get("question", "")).strip()
            if not q:
                self._send_json(400, {"ok": False, "error": "Missing 'question'"})
                return
            dec = guard.check_secret_text(q)
            if not dec.allowed:
                self._send_json(403, {"ok": False, "error": f"BLOCKED [{dec.rule}]: {dec.reason}"})
                return
            top_k = int(body.get("top_k", 5))
            res = asyncio.run(ENGINE.answer(q, top_k=top_k))
            self._send_json(200, {"ok": True, **res})
            return

        if self.path == "/search":
            q = str(body.get("query", "")).strip()
            top_k = int(body.get("top_k", 5))
            dec = guard.check_secret_text(q)
            if not dec.allowed:
                self._send_json(403, {"ok": False, "error": f"BLOCKED [{dec.rule}]: {dec.reason}"})
                return
            hits = ENGINE.search(q, top_k=top_k)
            self._send_json(
                200,
                {
                    "ok": True,
                    "vector_backend": ENGINE.vector_backend,
                    "results": [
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
                    ],
                },
            )
            return

        if self.path == "/read":
            rel = str(body.get("path", "")).strip()
            if rel.startswith("notes/"):
                rel = rel[len("notes/") :]
            res = ENGINE.read_note(
                rel,
                start_line=int(body.get("start_line", 1)),
                end_line=int(body.get("end_line", 200)),
            )
            code = 200 if res.get("ok") else 403
            self._send_json(code, res)
            return

        self._send_json(404, {"ok": False, "error": "Not found"})


def main() -> None:
    ENGINE.ensure_index()
    srv = ThreadingHTTPServer((LISTEN_HOST, LISTEN_PORT), StationHandler)

    def _shutdown(_signum: int, _frame: Any) -> None:
        threading.Thread(target=srv.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)
    print(f"[station] listening on {LISTEN_HOST}:{LISTEN_PORT} (uid={os.getuid()}, notes={NOTES_DIR})", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
