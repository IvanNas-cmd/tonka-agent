# Personal Knowledge Base (Sample Note)

This folder (`./notes`) is the **only** directory mounted into the isolated `tonka-ai-station` Docker container (read-only at `/data/notes`).

## Daily Schedule Example
- Monday & Wednesday mornings (09:00–12:00): deep engineering work.
- Friday afternoon: weekly retrospective and release prep.

## Favorite Tools
- Hybrid retrieval: SQLite FTS5 (BM25) combined with dense vector cosine similarity via Reciprocal Rank Fusion (RRF).
- Interface: Telegram Bot with human-in-the-loop approval buttons for all outbound actions.
