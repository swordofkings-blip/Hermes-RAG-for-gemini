# hermes-rag-for-gemini (Hermes Agent Memory Provider Plugin)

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
   # Example: ~/.hermes/plugins/hermes-rag-for-gemini  (or <HERMES_HOME>/plugins/hermes-rag-for-gemini)
   git clone <repo-url> ~/.hermes/plugins/hermes-rag-for-gemini
   ```
2. Provide your Google API key using either method (checked in this order):
   - **Live AI Router**: Automatically shares and decrypts the `"google"` key saved via Live AI Router's settings UI (`<HERMES_HOME>/live-ai-router/api_keys.json`).
   - **Hermes environment / `.env` / secret store**: Set `GEMINI_API_KEY` (or `GOOGLE_API_KEY`).
3. Restart Hermes Agent — `hermes-rag-for-gemini` is loaded automatically via `plugin.yaml`.

---

## Optional Environment Variables

| Variable | Default | Description |
|---|---|---|
| `GEMINI_API_KEY` / `GOOGLE_API_KEY` | *(required for cloud embeddings)* | Google AI Studio API key |
| `GEMINI_RAG_DECISION` | `1` | Set to `0` / `false` to disable Decisions API noise filtering & reranking |
| `GEMINI_DECISION_MODEL` | `gemini-decision-1` | Decisions API model ID |

---

## Scheduled Maintenance (`memory-audit-daily`)

To prevent accidental data loss, `hermes-rag-for-gemini` is **append-only**. For long-term use, we recommend registering a daily scheduled job (**`memory-audit-daily`**) via Hermes Agent's **Scheduled Jobs -> New Cron Job** UI (or by asking Hermes in chat):

- **Name**: `memory-audit-daily`
- **Frequency / Schedule**: `Daily` (e.g., `22:00` / cron `0 22 * * *`)
- **Prompt** (ready to copy & paste):
  ```text
  Use `rag_memory` (`list` / `search`) to review recent long-term memories and summarize any duplicates, outdated facts, or contradictions for user confirmation. Do not call `delete` without explicit user approval.
  ```
- **Or ask Hermes in chat**:
  > "Register a daily 22:00 scheduled job named `memory-audit-daily` using the prompt above."
- **Customization**: Feel free to adjust the schedule (e.g., weekly) or prompt to allow automatic `delete` for obvious duplicates if manual confirmation feels tedious (backing up `rag_memory.db` beforehand is recommended if you enable auto-deletion).

---

## Compatibility Note (Other Long-Term Memory Systems)

- **Running alongside other external long-term memory plugins/systems (e.g., Mem0, Zep) is not recommended.** Enabling multiple memory providers simultaneously causes duplicate `prefetch` context injection and diverging writes, leading to memory confusion and contradictions. Disable other external memory systems when using `hermes-rag-for-gemini`.
- Hermes's built-in `MEMORY.md` and `USER.md` are safe to use together because `hermes-rag-for-gemini` automatically mirrors their writes into `rag_memory.db` via `on_memory_write`.

---

> *Disclaimer: This is an independent open-source project and is not affiliated with, endorsed by, or sponsored by Google LLC.*
