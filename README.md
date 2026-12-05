# gemini-rag (Hermes Agent Memory Provider Plugin)

**English** | [日本語](README.ja.md)

An unlimited long-term semantic memory plugin for **Hermes Agent**, powered by **Gemini Embedding 2** (with automatic fallback to **Gemini Embedding 1** and offline SQLite keyword search) plus **Google Decisions API** noise filtering & parallel reranking.

Pairs naturally with **Live AI Router** using the same Google API key.

---

## Features

- **Multi-tier Embedding Fallback**: Uses `models/gemini-embedding-2` first, automatically falling back to `models/gemini-embedding-001` on rate limits/errors, and to local SQLite keyword search when offline.
- **Decisions API Noise Filter & Parallel Reranker**:
  - Filters out low-value small talk before persisting turns in `sync_turn`.
  - Reranks top semantic candidates in parallel during `prefetch` to inject only truly relevant memories (fails open to cosine similarity on error/timeout).
- **Automatic Memory Mirroring & Cross-Search**:
  - Mirrors `MEMORY.md` / `USER.md` writes (`on_memory_write`) and meaningful turns (`sync_turn`) asynchronously into `<HERMES_HOME>/memories/rag_memory.db`.
  - Exposes the `rag_memory` tool (`save`, `search`, `list`, `delete`) with fallback search across `state.db` session logs.
- **Zero External Dependencies**: Uses only Python standard library (`sqlite3`, `urllib.request`, `math`, etc.).

---

## Installation

1. Copy or clone this folder into your Hermes plugins directory:
   ```bash
   # Example: ~/.hermes/plugins/gemini-rag  (or <HERMES_HOME>/plugins/gemini-rag)
   git clone <repo-url> ~/.hermes/plugins/gemini-rag
   ```
2. Provide your Google API key via `GEMINI_API_KEY` (or `GOOGLE_API_KEY`) in Hermes's environment / `.env` / secret store.
3. Restart Hermes Agent — `gemini-rag` is loaded automatically via `plugin.yaml`.

---

## Optional Environment Variables

| Variable | Default | Description |
|---|---|---|
| `GEMINI_API_KEY` / `GOOGLE_API_KEY` | *(required for cloud embeddings)* | Google AI Studio API key |
| `GEMINI_RAG_DECISION` | `1` | Set to `0` / `false` to disable Decisions API noise filtering & reranking |
| `GEMINI_DECISION_MODEL` | `gemini-decision-1` | Decisions API model ID |
