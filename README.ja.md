# gemini-rag（Hermes Agent 長期記憶 RAG プラグイン）

[English](README.md) | **日本語**

**Hermes Agent** 向けの無制限・長期意味検索メモリープラグインです。  
**Gemini Embedding 2**（レート制限時は **Embedding 1**、オフライン時は **SQLite キーワード検索** へ自動フォールバック）と、**Google Decisions API** による保存価値フィルタ＆並列リランカーを組み合わせています。

**Live AI Router** と同じ Google API キーでそのまま併用できます。

---

## 主な機能

- **多段フォールバック検索**：`models/gemini-embedding-2` を優先し、制限・エラー時は `models/gemini-embedding-001`、オフライン時は SQLite キーワード検索へ自動切替。
- **Decisions API 保存フィルタ＆並列リランカー**：
  - `sync_turn` 時に雑談などのノイズを弾き、長期保存する価値のある内容だけを自動蓄積。
  - 毎ターンの `prefetch` で意味検索候補を並列リランクし、関連度の高い記憶だけを注入（障害・タイムアウト時はコサイン類似度順へフェイルオープン）。
- **自動ミラーリング＆過去ログ横断検索**：
  - `MEMORY.md` / `USER.md` への書き込み（`on_memory_write`）や意味のある会話ターン（`sync_turn`）を非同期で `<HERMES_HOME>/memories/rag_memory.db` へ蓄積。
  - `rag_memory` ツール（`save` / `search` / `list` / `delete`）を提供し、ヒットが少ない場合は `state.db` の過去会話ログも横断検索します。
- **追加ライブラリ不要**：Python 標準ライブラリのみで動作します。

---

## 導入手順

1. このフォルダを Hermes の `plugins` ディレクトリ配下へ配置します：
   ```bash
   # 例: ~/.hermes/plugins/gemini-rag （または <HERMES_HOME>/plugins/gemini-rag）
   git clone <repo-url> ~/.hermes/plugins/gemini-rag
   ```
2. Google API キーを Hermes の環境変数・`.env`・シークレットのいずれかに `GEMINI_API_KEY`（または `GOOGLE_API_KEY`）として設定します。
3. Hermes Agent を再起動すると `plugin.yaml` により自動で有効化されます。

---

## オプション環境変数

| 変数名 | 既定値 | 説明 |
|---|---|---|
| `GEMINI_API_KEY` / `GOOGLE_API_KEY` | *（クラウド埋め込み利用時に必須）* | Google AI Studio API キー |
| `GEMINI_RAG_DECISION` | `1` | `0` / `false` にすると Decisions API フィルタ・リランクを無効化 |
| `GEMINI_DECISION_MODEL` | `gemini-decision-1` | Decisions API のモデル ID |
