# hermes-rag-for-gemini（Hermes Agent 長期記憶 RAG プラグイン）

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
   # 例: ~/.hermes/plugins/hermes-rag-for-gemini （または <HERMES_HOME>/plugins/hermes-rag-for-gemini）
   git clone <repo-url> ~/.hermes/plugins/hermes-rag-for-gemini
   ```
2. Google API キーを以下のいずれかに設定します（上から順に参照）：
   - **Live AI Router** の設定画面で Google API キーを登録済みの場合（`<HERMES_HOME>/live-ai-router/api_keys.json` の `"google"` を自動復号・共有）
   - Hermes の環境変数・`.env`・シークレットの `GEMINI_API_KEY`（または `GOOGLE_API_KEY`）
3. Hermes Agent を再起動すると `plugin.yaml` により自動で有効化されます。

---

## オプション環境変数

| 変数名 | 既定値 | 説明 |
|---|---|---|
| `GEMINI_API_KEY` / `GOOGLE_API_KEY` | *（クラウド埋め込み利用時に必須）* | Google AI Studio API キー |
| `GEMINI_RAG_DECISION` | `1` | `0` / `false` にすると Decisions API フィルタ・リランクを無効化 |
| `GEMINI_DECISION_MODEL` | `gemini-decision-1` | Decisions API のモデル ID |

---

## 定期メンテナンス（スケジュール済みジョブ `memory-audit-daily`）

`hermes-rag-for-gemini` は誤削除を防ぐため **追記ベース** で記憶を保存します。長期運用による重複・古い情報・矛盾の蓄積を防ぐため、Hermes Agent の **スケジュール済みジョブ**（新しい Cron ジョブ）またはチャット指示で、日次の棚卸しジョブ **`memory-audit-daily`** を登録しておくことを推奨します。

- **名前**: `memory-audit-daily`
- **頻度 / スケジュール**: `毎日`（例：`22:00` / Cron 構文 `0 22 * * *`）
- **プロンプト**（そのままコピペして使えます）:
  ```text
  rag_memory の list / search を使って最近の長期記憶を点検し、重複・古い情報・矛盾している項目があれば確認待ちリストとして要約・提示してください。ユーザーの承認なしに自動で delete しないでください。
  ```
- **チャットで登録する場合の例**:
  > 「上のプロンプト内容で、毎日 22:00 実行の `memory-audit-daily` をスケジュール済みジョブに登録して」
- **運用スタイルの調整**: 確認が面倒な場合は、実行頻度（週1回など）やプロンプトを調整して「明確な重複のみ自動 `delete` する」運用にしても構いません（自動削除を許可する場合は事前に `rag_memory.db` のバックアップ推奨）。

---

## 注意事項（他の長期記憶システムとの併用）

- **他の外部長期記憶プラグイン・システム（Mem0 / Zep など）との同時併用は非推奨**です。複数の記憶システムを有効にすると `prefetch` による二重注入や保存内容の食い違いが起き、記憶の混同・矛盾の原因になります。`hermes-rag-for-gemini` を使用する場合は、外部の長期記憶システムは無効にして単体で運用してください。
- Hermes 標準の `MEMORY.md` / `USER.md` は `on_memory_write` により自動で `rag_memory.db` へミラーリングされるため、そのまま併用して問題ありません。

---

> ※ 本プロジェクトは独立したオープンソースプラグインであり、Google LLC の公式製品ではなく、同社による提携・推奨・支援を受けたものではありません。
