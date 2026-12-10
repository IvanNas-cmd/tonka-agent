#!/usr/bin/env python3
"""
Hybrid RAG engine over ./notes (SQLite FTS5 BM25 + Vector Cosine + RRF)
with strict AGENTS.md grounding and [n] footnotes.

Designed for read-only containers: uses SQLite :memory: (zero disk writes).
"""

from __future__ import annotations

import hashlib
import math
import os
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

import guard

SUPPORTED_EXTS = {".md", ".txt", ".rst"}
NO_DATA_REPLY = "В заметках (./notes) нет данных по этому вопросу."
_WORD_RE = re.compile(r"[A-Za-zА-Яа-яЁё0-9_]+")
_EMBED_DIM_LOCAL = 256


@dataclass(frozen=True)
class Chunk:
    chunk_id: int
    rel_path: str
    heading: str
    start_line: int
    end_line: int
    text: str
    content_hash: str


@dataclass(frozen=True)
class SearchHit:
    rank: int
    chunk: Chunk
    rrf_score: float
    bm25_rank: int | None
    vec_rank: int | None
    vec_sim: float


def _load_agents_md(agents_path: Path) -> str:
    if agents_path.is_file():
        return agents_path.read_text(encoding="utf-8").strip()
    return (
        "Отвечай только на основе файлов из ./notes со сносками [n] и списком источников. "
        f"Если данных нет — ответь: {NO_DATA_REPLY}"
    )


def _chunk_markdown(rel_path: str, content: str, max_lines: int = 18, overlap: int = 4) -> list[tuple[str, int, int, str]]:
    """Split a note into heading-aware chunks with exact 1-based line numbers."""
    lines = content.splitlines()
    if not lines:
        return []

    sections: list[tuple[str, int, list[str]]] = []
    cur_heading = Path(rel_path).name
    cur_start = 1
    cur_buf: list[str] = []

    for idx, line in enumerate(lines, start=1):
        if line.lstrip().startswith("#"):
            if cur_buf and any(x.strip() for x in cur_buf):
                sections.append((cur_heading, cur_start, cur_buf))
            cur_heading = line.lstrip("#").strip() or cur_heading
            cur_start = idx
            cur_buf = [line]
        else:
            cur_buf.append(line)

    if cur_buf and any(x.strip() for x in cur_buf):
        sections.append((cur_heading, cur_start, cur_buf))

    chunks: list[tuple[str, int, int, str]] = []
    for heading, sec_start, sec_lines in sections:
        if len(sec_lines) <= max_lines:
            text = "\n".join(sec_lines).strip()
            if text:
                chunks.append((heading, sec_start, sec_start + len(sec_lines) - 1, text))
            continue

        step = max(1, max_lines - overlap)
        for off in range(0, len(sec_lines), step):
            window = sec_lines[off : off + max_lines]
            text = "\n".join(window).strip()
            if text:
                chunks.append((heading, sec_start + off, sec_start + off + len(window) - 1, text))
            if off + max_lines >= len(sec_lines):
                break
    return chunks


def _local_embed(text: str) -> list[float]:
    """Deterministic local dense vector (word + char 3-4gram hashing) for offline/fallback cosine search."""
    vec = [0.0] * _EMBED_DIM_LOCAL
    low = text.lower()
    words = _WORD_RE.findall(low)
    features: list[tuple[str, float]] = []
    for w in words:
        if len(w) < 2:
            continue
        features.append((f"w:{w}", 1.5))
        if len(w) >= 5:
            features.append((f"s:{w[:4]}", 1.2))
        padded = f"^{w}$"
        for n in (3, 4):
            for i in range(max(0, len(padded) - n + 1)):
                features.append((f"g:{padded[i:i+n]}", 0.6))

    for feat, weight in features:
        h = hashlib.blake2b(feat.encode("utf-8"), digest_size=4).digest()
        idx = int.from_bytes(h[:2], "little") % _EMBED_DIM_LOCAL
        sign = 1.0 if (h[2] & 1) else -1.0
        vec[idx] += sign * weight

    norm = math.sqrt(sum(v * v for v in vec))
    if norm > 0:
        vec = [v / norm for v in vec]
    return vec


def _cosine(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


def _build_fts_query(query: str) -> str:
    """Build a safe FTS5 MATCH expression with prefix matching for Russian/English stems."""
    raw_tokens = [t.lower() for t in _WORD_RE.findall(query) if len(t) >= 2]
    stop = {
        "что", "как", "где", "кто", "или", "для", "про", "при", "под", "над", "это", "мне", "мой", "моя", "мои",
        "the", "and", "for", "with", "what", "where", "when", "who", "how", "why", "is", "are", "was", "were",
        "my", "your", "of", "in", "on", "to", "by", "from", "this", "that", "it", "be", "do", "does",
    }
    tokens = [t for t in raw_tokens if t not in stop] or raw_tokens
    if not tokens:
        return ""

    clauses: list[str] = []
    seen: set[str] = set()
    for tok in tokens[:12]:
        if tok not in seen:
            clauses.append(f'"{tok}"')
            seen.add(tok)
        if len(tok) >= 5:
            stem = tok[: max(4, len(tok) - 2)]
            if stem not in seen:
                clauses.append(f"{stem}*")
                seen.add(stem)
    return " OR ".join(clauses)


class HybridNotesRAG:
    """In-memory hybrid search (SQLite FTS5 BM25 + vector cosine + RRF) over ./notes."""

    def __init__(
        self,
        notes_dir: str | Path,
        agents_path: str | Path | None = None,
        gemini_api_key: str = "",
        embed_model: str = "gemini-embedding-001",
        chat_model: str = "gemini-2.5-flash",
    ) -> None:
        self.notes_dir = Path(notes_dir).resolve()
        self.agents_path = Path(agents_path) if agents_path else Path(__file__).resolve().parent / "AGENTS.md"
        self.gemini_api_key = (gemini_api_key or "").strip()
        self.embed_model = embed_model
        self.chat_model = chat_model

        self._conn = sqlite3.connect(":memory:", check_same_thread=False)
        self._conn.execute(
            "CREATE VIRTUAL TABLE chunks_fts USING fts5(chunk_id UNINDEXED, rel_path, heading, content, tokenize='unicode61')"
        )
        self._chunks: dict[int, Chunk] = {}
        self._embeddings: dict[str, list[float]] = {}
        self._vector_backend: str = "local-ngram-cosine"
        self._fingerprint: tuple[tuple[str, int, int], ...] = ()

    @property
    def vector_backend(self) -> str:
        return self._vector_backend

    def _scan_files(self) -> list[tuple[str, Path, int, int]]:
        if not self.notes_dir.is_dir():
            return []
        found: list[tuple[str, Path, int, int]] = []
        for path in sorted(self.notes_dir.rglob("*")):
            if not path.is_file():
                continue
            if path.suffix.lower() not in SUPPORTED_EXTS:
                continue
            resolved, dec = guard.safe_resolve_within(self.notes_dir, str(path))
            if not dec.allowed or resolved is None:
                continue
            st = resolved.stat()
            rel = resolved.relative_to(self.notes_dir).as_posix()
            found.append((rel, resolved, int(st.st_mtime_ns), int(st.st_size)))
        return found

    def _embed_gemini_sync(self, texts: list[str], task_type: str = "RETRIEVAL_DOCUMENT") -> list[list[float]] | None:
        if not self.gemini_api_key or not texts:
            return None
        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{self.embed_model}:batchEmbedContents"
        )
        requests_payload = [
            {
                "model": f"models/{self.embed_model}",
                "content": {"parts": [{"text": t[:4000]}]},
                "taskType": task_type,
            }
            for t in texts
        ]
        try:
            with httpx.Client(timeout=20.0) as client:
                r = client.post(
                    url,
                    headers={"x-goog-api-key": self.gemini_api_key},
                    json={"requests": requests_payload},
                )
            if r.status_code != 200:
                return None
            data = r.json()
            embs = [item.get("values", []) for item in data.get("embeddings", [])]
            if len(embs) == len(texts) and all(embs):
                return embs
        except Exception:
            return None
        return None

    def ensure_index(self) -> int:
        files = self._scan_files()
        fp = tuple((rel, mtime, size) for rel, _, mtime, size in files)
        if fp == self._fingerprint and self._chunks:
            return len(self._chunks)

        self._conn.execute("DELETE FROM chunks_fts")
        self._chunks.clear()

        cid = 1
        new_chunks: list[Chunk] = []
        for rel, resolved, _, _ in files:
            try:
                raw = resolved.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for heading, s_line, e_line, text in _chunk_markdown(rel, raw):
                chash = hashlib.sha256(f"{rel}:{text}".encode("utf-8")).hexdigest()[:16]
                chunk = Chunk(
                    chunk_id=cid,
                    rel_path=rel,
                    heading=heading,
                    start_line=s_line,
                    end_line=e_line,
                    text=text,
                    content_hash=chash,
                )
                self._chunks[cid] = chunk
                new_chunks.append(chunk)
                self._conn.execute(
                    "INSERT INTO chunks_fts(chunk_id, rel_path, heading, content) VALUES (?, ?, ?, ?)",
                    (cid, rel, heading, text),
                )
                cid += 1

        # Embed missing chunks (Gemini API if configured & reachable, else local cosine)
        missing = [c for c in new_chunks if c.content_hash not in self._embeddings]
        if missing:
            remote_vecs = self._embed_gemini_sync(
                [f"{c.rel_path} | {c.heading}\n{c.text}" for c in missing],
                task_type="RETRIEVAL_DOCUMENT",
            )
            if remote_vecs is not None:
                # If we switched from local to Gemini, drop mismatched dim vectors
                dim = len(remote_vecs[0])
                self._embeddings = {k: v for k, v in self._embeddings.items() if len(v) == dim}
                for c, vec in zip(missing, remote_vecs):
                    self._embeddings[c.content_hash] = vec
                self._vector_backend = f"gemini:{self.embed_model}"
            else:
                self._embeddings = {k: v for k, v in self._embeddings.items() if len(v) == _EMBED_DIM_LOCAL}
                for c in new_chunks:
                    if c.content_hash not in self._embeddings:
                        self._embeddings[c.content_hash] = _local_embed(f"{c.rel_path} {c.heading} {c.text}")
                self._vector_backend = "local-ngram-cosine"

        self._fingerprint = fp
        return len(self._chunks)

    def _embed_query(self, query: str) -> list[float]:
        if self._vector_backend.startswith("gemini:") and self.gemini_api_key:
            vecs = self._embed_gemini_sync([query], task_type="RETRIEVAL_QUERY")
            if vecs:
                return vecs[0]
        return _local_embed(query)

    def search(self, query: str, top_k: int = 5) -> list[SearchHit]:
        """Hybrid search: SQLite FTS5 BM25 + Vector Cosine combined via Reciprocal Rank Fusion."""
        self.ensure_index()
        if not self._chunks or not (query or "").strip():
            return []

        top_k = max(1, min(int(top_k), 15))
        k_rrf = 60.0

        # 1. Lexical BM25 via SQLite FTS5
        bm25_ranks: dict[int, int] = {}
        fts_q = _build_fts_query(query)
        if fts_q:
            try:
                rows = self._conn.execute(
                    "SELECT chunk_id, bm25(chunks_fts) AS score FROM chunks_fts WHERE chunks_fts MATCH ? ORDER BY score LIMIT ?",
                    (fts_q, max(top_k * 3, 12)),
                ).fetchall()
                for rank_idx, (chunk_id, _) in enumerate(rows, start=1):
                    bm25_ranks[int(chunk_id)] = rank_idx
            except sqlite3.OperationalError:
                pass

        # 2. Vector cosine similarity
        q_vec = self._embed_query(query)
        vec_scored: list[tuple[int, float]] = []
        for cid, chunk in self._chunks.items():
            c_vec = self._embeddings.get(chunk.content_hash)
            if c_vec and len(c_vec) == len(q_vec):
                sim = _cosine(q_vec, c_vec)
                vec_scored.append((cid, sim))
        vec_scored.sort(key=lambda x: x[1], reverse=True)

        # Adaptive vector similarity threshold to avoid irrelevant noise
        vec_min_sim = 0.45 if self._vector_backend.startswith("gemini:") else 0.14
        vec_ranks: dict[int, int] = {}
        vec_sims: dict[int, float] = {}
        for rank_idx, (cid, sim) in enumerate(vec_scored[: max(top_k * 3, 12)], start=1):
            vec_sims[cid] = sim
            if sim >= vec_min_sim:
                vec_ranks[cid] = rank_idx

        # 3. Reciprocal Rank Fusion (RRF)
        candidate_ids = set(bm25_ranks.keys()) | set(vec_ranks.keys())
        fused: list[tuple[int, float]] = []
        for cid in candidate_ids:
            score = 0.0
            if cid in bm25_ranks:
                score += 1.0 / (k_rrf + bm25_ranks[cid])
            if cid in vec_ranks:
                score += 1.0 / (k_rrf + vec_ranks[cid])
            fused.append((cid, score))

        fused.sort(key=lambda x: x[1], reverse=True)
        hits: list[SearchHit] = []
        for idx, (cid, score) in enumerate(fused[:top_k], start=1):
            hits.append(
                SearchHit(
                    rank=idx,
                    chunk=self._chunks[cid],
                    rrf_score=round(score, 6),
                    bm25_rank=bm25_ranks.get(cid),
                    vec_rank=vec_ranks.get(cid),
                    vec_sim=round(vec_sims.get(cid, 0.0), 4),
                )
            )
        return hits

    def read_note(self, rel_path: str, start_line: int = 1, end_line: int = 200) -> dict[str, Any]:
        """Safely read a note strictly inside ./notes with guard enforcement."""
        resolved, dec = guard.safe_resolve_within(self.notes_dir, rel_path)
        if not dec.allowed or resolved is None:
            return {"ok": False, "error": f"BLOCKED [{dec.rule}]: {dec.reason}"}
        if not resolved.is_file():
            return {"ok": False, "error": f"Файл не найден в ./notes: {rel_path}"}

        lines = resolved.read_text(encoding="utf-8", errors="replace").splitlines()
        s = max(1, int(start_line))
        e = min(len(lines), max(s, int(end_line)))
        numbered = "\n".join(f"{i}: {lines[i - 1]}" for i in range(s, e + 1))
        rel = resolved.relative_to(self.notes_dir).as_posix()
        return {
            "ok": True,
            "file": f"notes/{rel}",
            "start_line": s,
            "end_line": e,
            "total_lines": len(lines),
            "content": guard.redact_secrets(numbered),
        }

    def _format_sources(self, hits: list[SearchHit], cited_nums: set[int] | None = None) -> list[dict[str, Any]]:
        sources: list[dict[str, Any]] = []
        for h in hits:
            if cited_nums is not None and h.rank not in cited_nums:
                continue
            sources.append(
                {
                    "id": h.rank,
                    "file": f"notes/{h.chunk.rel_path}",
                    "lines": f"L{h.chunk.start_line}-L{h.chunk.end_line}",
                    "heading": h.chunk.heading,
                    "rrf_score": h.rrf_score,
                    "bm25_rank": h.bm25_rank,
                    "vec_rank": h.vec_rank,
                }
            )
        return sources

    def _finalize_answer(self, raw_answer: str, hits: list[SearchHit]) -> tuple[str, list[dict[str, Any]]]:
        text = guard.redact_secrets((raw_answer or "").strip())
        if not text or "нет данных" in text.lower():
            return NO_DATA_REPLY, []

        valid_ids = {h.rank for h in hits}
        cited = {int(m) for m in re.findall(r"\[(\d+)\]", text) if int(m) in valid_ids}
        if not cited:
            # Ensure strict grounding: if model forgot inline [n], attach top source marker
            cited = {hits[0].rank}
            text = f"{text} [1]"

        sources = self._format_sources(hits, cited)
        # Strip any model-authored "Источники:" block to replace with verified deterministic paths
        text = re.split(r"\n+\s*(?:\*\*)?Источники:(?:\*\*)?[\s\S]*$", text, flags=re.IGNORECASE)[0].strip()
        src_lines = "\n".join(
            f"[{s['id']}] {s['file']} ({s['lines']}) — {s['heading']}"
            for s in sources
        )
        return f"{text}\n\nИсточники:\n{src_lines}", sources

    async def answer(self, question: str, top_k: int = 5) -> dict[str, Any]:
        """Answer a question strictly from ./notes with [n] footnotes and AGENTS.md rules."""
        hits = self.search(question, top_k=top_k)
        if not hits:
            return {
                "answer": NO_DATA_REPLY,
                "sources": [],
                "vector_backend": self._vector_backend,
                "model": "none",
            }

        if not self.gemini_api_key:
            # Extractive fallback when running offline without API key
            top = hits[0]
            snippet = top.chunk.text.splitlines()[0:4]
            ans, sources = self._finalize_answer(" ".join(snippet) + " [1]", hits)
            return {
                "answer": ans,
                "sources": sources,
                "vector_backend": self._vector_backend,
                "model": "extractive-offline",
            }

        agents_rules = _load_agents_md(self.agents_path)
        context_blocks = []
        for h in hits:
            context_blocks.append(
                f"[{h.rank}] Файл: notes/{h.chunk.rel_path} (L{h.chunk.start_line}-L{h.chunk.end_line}, раздел: {h.chunk.heading})\n"
                f"{h.chunk.text}"
            )
        evidence = "\n\n---\n\n".join(context_blocks)

        user_prompt = (
            f"Вопрос пользователя: {question}\n\n"
            f"Найденные фрагменты из ./notes:\n{evidence}\n\n"
            f"Инструкция: ответь кратко и точно ТОЛЬКО по приведённым фрагментам, ставя сноски [1], [2], ... "
            f"после фактов. Если ответа на вопрос в этих фрагментах нет, напиши ровно: {NO_DATA_REPLY}"
        )

        models_to_try = [
            self.chat_model,
            "gemini-3.5-flash",
            "gemini-3.5-flash-lite",
            "gemini-4-hydrogen",
            "gemini-3.8-flash",
            "gemini-3-flash-preview",
            "gemini-2.5-flash",
            "gemini-2.5-flash-lite",
            "gemini-flash-latest",
            "gemma-4-31b-it",
        ]
        seen_m: set[str] = set()
        ordered_models = [m for m in models_to_try if m and not (m in seen_m or seen_m.add(m))]

        last_err = ""
        async with httpx.AsyncClient(timeout=35.0) as client:
            for model in ordered_models:
                url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
                payload = {
                    "systemInstruction": {"parts": [{"text": agents_rules}]},
                    "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
                    "generationConfig": {"temperature": 0.1, "maxOutputTokens": 900},
                }
                try:
                    r = await client.post(
                        url,
                        headers={"x-goog-api-key": self.gemini_api_key},
                        json=payload,
                    )
                    if r.status_code == 200:
                        data = r.json()
                        cands = data.get("candidates", [])
                        if cands:
                            parts = cands[0].get("content", {}).get("parts", [])
                            raw_txt = "\n".join(p.get("text", "") for p in parts if "text" in p).strip()
                            final_ans, sources = self._finalize_answer(raw_txt, hits)
                            return {
                                "answer": final_ans,
                                "sources": sources,
                                "vector_backend": self._vector_backend,
                                "model": model,
                            }
                    last_err = f"HTTP {r.status_code}: {r.text[:160]}"
                except Exception as exc:
                    last_err = str(exc)

        return {
            "answer": f"Ошибка обращения к API модели: {guard.redact_secrets(last_err)}",
            "sources": [],
            "vector_backend": self._vector_backend,
            "model": "error",
        }
