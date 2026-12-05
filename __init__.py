"""
@title Hermes Memory Provider Plugin: hermes-rag-for-gemini
@description
  Google AI Studio の Gemini Embedding 2 (models/gemini-embedding-2) を本命とし、
  レート制限・エラー時に Gemini Embedding 1 (models/gemini-embedding-001)、
  さらにオフライン時は SQLite キーワード検索へフォールバックする無制限の長期意味検索メモリー。
  毎ターンの prefetch() で関連記憶を自動抽出し、rag_memory ツールで保存・検索・一覧・削除を行う。
"""

from __future__ import annotations

import base64
import ctypes
import datetime
import json
import logging
import math
import os
import re
import sqlite3
import sys
import urllib.error
import urllib.request
from ctypes import wintypes
from pathlib import Path
from typing import Any

from agent.memory_provider import MemoryProvider, spawn_context_thread
from agent.secret_scope import get_secret

def _default_hermes_home() -> Path:
    """HERMES_HOME 未設定時はプラグイン配置位置 (HERMES_HOME/plugins/hermes-rag-for-gemini) または ~/.hermes を返す。"""
    env_home = os.environ.get("HERMES_HOME", "").strip()
    if env_home:
        return Path(env_home)
    candidate = Path(__file__).resolve().parent.parent.parent
    if (candidate / "plugins").is_dir():
        return candidate
    return Path.home() / ".hermes"


# オプションの送信前伏せ字フィルターがあれば読み込む（無ければ素通し）
_PROXY_DIR = str(_default_hermes_home() / "gemini-live-proxy")
if _PROXY_DIR not in sys.path:
    sys.path.insert(0, _PROXY_DIR)
try:
    from privacy_filter import redact_text as _redact_text
except Exception:
    def _redact_text(text: str) -> tuple[str, list[str]]:
        return text, []

logger = logging.getLogger("plugins.hermes_rag_for_gemini")

# 本命とフォールバックのモデルID（実APIのモデル一覧で確認済み）
PRIMARY_EMBED_MODEL = "models/gemini-embedding-2"
FALLBACK_EMBED_MODEL = "models/gemini-embedding-001"
EMBED_API_BASE = "https://generativelanguage.googleapis.com/v1beta"
EMBED_TIMEOUT_SEC = 15
# Decisions API による保存価値フィルタ＆検索リランカー設定（失敗時は既存挙動へ自動フォールバック）
DECISIONS_URL = f"{EMBED_API_BASE}/decisions"
DECISIONS_MODEL = os.environ.get("GEMINI_DECISION_MODEL", "gemini-decision-1")
DECISIONS_RAG_ENABLED = os.environ.get("GEMINI_RAG_DECISION", "1").strip().lower() not in ("0", "false", "off", "no")
DECISION_RERANK_TIMEOUT_SEC = 2.0  # prefetch の体感速度を落とさないための短めタイムアウト（秒）
DECISION_SAVE_TIMEOUT_SEC = 4.0  # sync_turn は裏スレッド実行のため少し余裕を持たせる（秒）
RERANK_CANDIDATES = 12  # リランク前に Embedding で広めに拾う候補件数
RERANK_PRE_MIN_SCORE = 0.30  # リランク前の候補足切りスコア
RERANK_MIN_PROB = 0.35  # Decisions API で関連ありとみなす最低確率
SAVE_WORTH_MIN_PROB = 0.45  # sync_turn で長期保存すべきとみなす最低確率
# prefetch で自動注入する最大件数と最低類似度しきい値（間接的な関連も先回りで拾えるよう 0.35 に設定）
DEFAULT_TOP_K = 5
MIN_SIMILARITY_SCORE = 0.35
MAX_PREFETCH_CHARS = 2400


def _win_dpapi_unprotect(enc_bytes: bytes) -> bytes:
    """Windows DPAPI (CurrentUser) で暗号化されたバイト列を標準ライブラリのみで復号する。"""
    class _DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    buf = ctypes.create_string_buffer(enc_bytes, len(enc_bytes))
    in_blob = _DATA_BLOB(len(enc_bytes), buf)
    out_blob = _DATA_BLOB()
    ok = ctypes.windll.crypt32.CryptUnprotectData(
        ctypes.byref(in_blob), None, None, None, None, 0, ctypes.byref(out_blob)
    )
    if not ok:
        raise RuntimeError("CryptUnprotectData failed")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(out_blob.pbData)


def _load_router_google_api_key(home: Path) -> str:
    """Live AI Router の暗号化保管庫 (api_keys.json) から 'google' キーを復号取得する。"""
    override = os.environ.get("LIVE_AI_ROUTER_API_KEYS_PATH", "").strip()
    store_path = Path(override) if override else (home / "live-ai-router" / "api_keys.json")
    if not store_path.is_file():
        return ""
    try:
        doc = json.loads(store_path.read_text(encoding="utf-8"))
        entry = (doc.get("keys") or {}).get("google") if isinstance(doc, dict) else None
        if not isinstance(entry, dict):
            return ""
        scheme = str(entry.get("scheme") or "").strip().lower()
        b64 = str(entry.get("protected_b64") or "").strip()
        if not b64:
            return ""
        if sys.platform == "win32" and scheme in ("", "windows-dpapi", "windows-dpapi-current-user"):
            return _win_dpapi_unprotect(base64.b64decode(b64)).decode("utf-8", errors="replace").strip()
        # 非 Windows 環境では Live AI Router 同梱の crypto_store.py があれば利用する
        router_dir = store_path.parent
        if (router_dir / "crypto_store.py").is_file():
            if str(router_dir) not in sys.path:
                sys.path.insert(0, str(router_dir))
            from crypto_store import decrypt_secret
            return str(decrypt_secret(b64, scheme) or "").strip()
    except Exception:
        return ""
    return ""


def _cosine_similarity(vec_a: list[float], vec_b: list[float]) -> float:
    """2つの同次元ベクトル間のコサイン類似度を計算する。"""
    if not vec_a or not vec_b or len(vec_a) != len(vec_b):
        return 0.0
    dot = sum(a * b for a, b in zip(vec_a, vec_b))
    norm_a = math.sqrt(sum(a * a for a in vec_a))
    norm_b = math.sqrt(sum(b * b for b in vec_b))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return dot / (norm_a * norm_b)


def _keyword_score(query: str, text: str) -> float:
    """オフライン／別モデル行向けの軽量キーワード一致スコア（0.0〜0.65）。"""
    q_clean = query.strip().lower()
    t_clean = text.lower()
    if not q_clean or not t_clean:
        return 0.0
    if q_clean in t_clean:
        return 0.65
    # 空白区切りトークン＋2文字バイグラムで日本語の部分一致も拾う
    tokens = [w for w in q_clean.split() if len(w) >= 2]
    if not tokens and len(q_clean) >= 2:
        tokens = [q_clean[i : i + 2] for i in range(0, min(len(q_clean) - 1, 20))]
    if not tokens:
        return 0.0
    hits = sum(1 for tok in tokens if tok in t_clean)
    return 0.55 * (hits / len(tokens))


class GeminiRagMemoryProvider(MemoryProvider):
    """Gemini Embedding 2 → Embedding 1 フォールバック対応の SQLite RAG メモリープロバイダ。"""

    def __init__(self) -> None:
        self._api_key: str = ""
        self._db_path: Path | None = None
        self._state_db_path: Path | None = None
        self._hermes_home: Path | None = None
        self._session_id: str = ""
        self._agent_context: str = "primary"
        self._sync_thread: Any = None

    @property
    def name(self) -> str:
        return "hermes-rag-for-gemini"

    def _resolve_api_key(self, hermes_home: str | None = None) -> str:
        """Live AI Router 暗号化保管庫、secret_scope、環境変数、.env の順で API キーを取得する。"""
        home = Path(hermes_home) if hermes_home else _default_hermes_home()
        # Live AI Router の設定画面で保存した単一キー設定をそのまま共有できるようにする
        router_key = _load_router_google_api_key(home)
        if router_key:
            return router_key
        for k in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
            val = (get_secret(k) or os.environ.get(k) or "").strip()
            if val:
                return val
        env_file = home / ".env"
        if env_file.is_file():
            for raw in env_file.read_text(encoding="utf-8", errors="ignore").splitlines():
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                if k.strip() in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
                    cleaned = v.strip().strip('"').strip("'")
                    if cleaned:
                        return cleaned
        return ""

    def is_available(self) -> bool:
        """ネットワーク通信なしで有効化可否を判定する。"""
        return bool(self._resolve_api_key())

    def initialize(self, session_id: str, **kwargs: Any) -> None:
        """プロバイダ初期化：SQLite DB とテーブルを準備する。"""
        self._session_id = session_id
        self._agent_context = str(kwargs.get("agent_context") or "primary")
        hermes_home = kwargs.get("hermes_home") or str(_default_hermes_home())
        self._hermes_home = Path(hermes_home)
        self._api_key = self._resolve_api_key(hermes_home)
        mem_dir = self._hermes_home / "memories"
        mem_dir.mkdir(parents=True, exist_ok=True)
        self._db_path = mem_dir / "rag_memory.db"
        self._state_db_path = self._hermes_home / "state.db"
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        assert self._db_path is not None
        conn = sqlite3.connect(str(self._db_path), timeout=10.0)
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS rag_memories (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    category TEXT NOT NULL DEFAULT 'general',
                    content TEXT NOT NULL,
                    embed_model TEXT NOT NULL DEFAULT '',
                    embedding_json TEXT NOT NULL DEFAULT '[]',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.commit()

    def _call_embed_api(self, model: str, text: str, task_type: str) -> list[float]:
        """Google AI Studio の embedContent REST API を呼び出してベクトルを返す（送信前に自動伏せ字化）。"""
        safe_text, hits = _redact_text(text)
        if hits:
            logger.info("privacy-filter redacted before Gemini Embedding send: %s", hits)
        url = f"{EMBED_API_BASE}/{model}:embedContent?key={self._api_key}"
        payload = {
            "model": model,
            "content": {"parts": [{"text": safe_text}]},
            "taskType": task_type,
        }
        req = urllib.request.Request(
            url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json; charset=utf-8"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=EMBED_TIMEOUT_SEC) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        values = (data.get("embedding") or {}).get("values")
        if not isinstance(values, list) or not values:
            raise RuntimeError(f"Empty embedding returned by {model}")
        return [float(x) for x in values]

    def _embed_with_fallback(self, text: str, task_type: str) -> tuple[str, list[float]]:
        """
        本命: models/gemini-embedding-2
        フォールバック: models/gemini-embedding-001
        どちらも失敗した場合は ("", []) を返してキーワード検索へ落とす。
        """
        if not self._api_key:
            return "", []
        for model in (PRIMARY_EMBED_MODEL, FALLBACK_EMBED_MODEL):
            try:
                vec = self._call_embed_api(model, text, task_type)
                return model, vec
            except Exception as exc:
                logger.warning("Embedding failed on %s (%s); trying next fallback", model, exc)
        return "", []

    def _save_item(self, content: str, category: str = "general") -> dict[str, Any]:
        """長期記憶をベクトル化して SQLite へ保存する（同一本文の重複登録はスキップ）。"""
        text = content.strip()
        if not text:
            return {"ok": False, "error": "content が空です"}
        cat = (category or "general").strip() or "general"
        # 完全に同じ内容が既に存在する場合は重複保存しない
        with self._connect() as conn:
            dup = conn.execute(
                "SELECT id, embed_model, updated_at FROM rag_memories WHERE content = ? LIMIT 1",
                (text,),
            ).fetchone()
            if dup:
                return {"ok": True, "id": dup[0], "category": cat, "embed_model": dup[1], "deduplicated": True, "updated_at": dup[2]}

        now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
        model_used, vec = self._embed_with_fallback(f"[{cat}] {text}", "RETRIEVAL_DOCUMENT")
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO rag_memories (category, content, embed_model, embedding_json, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (cat, text, model_used, json.dumps(vec), now, now),
            )
            conn.commit()
            mem_id = cur.lastrowid
        return {
            "ok": True,
            "id": mem_id,
            "category": cat,
            "embed_model": model_used or "keyword-only",
            "dims": len(vec),
            "created_at": now,
        }

    def _search_items(self, query: str, top_k: int = DEFAULT_TOP_K, min_score: float = MIN_SIMILARITY_SCORE) -> list[dict[str, Any]]:
        """
        意味検索（同一モデルのベクトル同士でコサイン類似度）＋
        モデル違い／オフライン時のキーワード一致スコア補完で上位件数を返す。
        """
        if not self._db_path or not self._db_path.is_file():
            return []
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, category, content, embed_model, embedding_json, updated_at FROM rag_memories ORDER BY id DESC"
            ).fetchall()
        if not rows:
            return []

        q_model, q_vec = self._embed_with_fallback(query, "RETRIEVAL_QUERY")
        scored: list[tuple[float, dict[str, Any]]] = []
        for row_id, cat, content, row_model, emb_json, updated_at in rows:
            score = 0.0
            if q_vec and row_model == q_model and emb_json and emb_json != "[]":
                try:
                    row_vec = json.loads(emb_json)
                    score = _cosine_similarity(q_vec, row_vec)
                except Exception:
                    score = 0.0
            # ベクトル空間が異なる行（Embedding 1 と 2 混在）やオフライン時はキーワードスコアで補完
            kw = _keyword_score(query, f"{cat} {content}")
            final_score = max(score, kw)
            if final_score >= min_score:
                scored.append((
                    final_score,
                    {
                        "id": row_id,
                        "category": cat,
                        "content": content,
                        "updated_at": updated_at,
                        "score": round(final_score, 3),
                        "embed_model": row_model or "keyword-only",
                    },
                ))

        scored.sort(key=lambda x: x[0], reverse=True)
        return [item for _, item in scored[: max(1, top_k)]]

    def _extract_jp_keywords(self, query: str) -> list[str]:
        """日本語・英語のクエリから state.db の LIKE 検索向けキーワードを抽出する。"""
        # カタカナ連続・漢字連続・英数字連続を抽出（助詞や記号で自然に区切られる）
        terms = re.findall(r"[ァ-ヶー]{2,}|[一-龥]{2,}|[A-Za-z0-9_.\-]{2,}", query)
        # 重複排除しつつ長い語を優先
        seen: set[str] = set()
        unique: list[str] = []
        for t in sorted(terms, key=len, reverse=True):
            low = t.lower()
            if low not in seen and low not in ("以前", "過去", "回答", "質問", "記憶", "履歴", "問題"):
                seen.add(low)
                unique.append(t)
        if not unique and query.strip():
            unique.append(query.strip()[:24])
        return unique[:4]

    def _search_state_db(self, query: str, limit: int = 5) -> list[dict[str, Any]]:
        """
        rag_memory.db に未登録の過去会話も拾えるよう、
        Hermes 本体の state.db (messages) を日本語部分一致 (LIKE) で横断検索する。
        """
        state_db = getattr(self, "_state_db_path", None)
        if not state_db or not state_db.is_file():
            return []
        keywords = self._extract_jp_keywords(query)
        if not keywords:
            return []
        where_clauses = " OR ".join(["content LIKE ?" for _ in keywords])
        params: list[Any] = [f"%{kw}%" for kw in keywords]
        sql = (
            f"SELECT id, session_id, role, content, timestamp FROM messages "
            f"WHERE role IN ('user', 'assistant') AND content IS NOT NULL AND ({where_clauses}) "
        )
        if self._session_id:
            sql += "AND session_id != ? "
            params.append(self._session_id)
        sql += "ORDER BY id DESC LIMIT ?"
        params.append(max(1, min(limit, 10)))

        results: list[dict[str, Any]] = []
        try:
            conn = sqlite3.connect(f"file:{state_db}?mode=ro", uri=True, timeout=5.0)
            try:
                rows = conn.execute(sql, params).fetchall()
                for msg_id, sid, role, content, ts in rows:
                    snippet = str(content).strip()
                    if len(snippet) > 350:
                        snippet = snippet[:350] + "…"
                    # ユーザー質問にヒットした場合、同じセッションの直後のAI回答もペアで取得する
                    if role == "user":
                        reply_row = conn.execute(
                            "SELECT content FROM messages WHERE session_id = ? AND id > ? AND role = 'assistant' AND content IS NOT NULL ORDER BY id ASC LIMIT 1",
                            (sid, msg_id),
                        ).fetchone()
                        if reply_row and reply_row[0]:
                            reply_txt = str(reply_row[0]).strip()
                            if len(reply_txt) > 350:
                                reply_txt = reply_txt[:350] + "…"
                            snippet = f"Q: {snippet}\nA: {reply_txt}"
                    ts_str = str(ts or "")
                    if isinstance(ts, (int, float)) and ts > 1_000_000_000:
                        ts_str = datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")
                    results.append({
                        "id": f"session_msg_{msg_id}",
                        "category": f"past_chat:{role}",
                        "content": snippet,
                        "updated_at": ts_str,
                        "score": 0.6,
                        "embed_model": "state.db(LIKE)",
                        "session_id": sid,
                    })
            finally:
                conn.close()
        except Exception as exc:
            logger.warning("state.db fallback search failed: %s", exc)
            return []
        return results

    def _list_items(self, limit: int = 20) -> list[dict[str, Any]]:
        if not self._db_path or not self._db_path.is_file():
            return []
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, category, content, embed_model, updated_at FROM rag_memories ORDER BY id DESC LIMIT ?",
                (max(1, min(limit, 100)),),
            ).fetchall()
        return [
            {"id": r[0], "category": r[1], "content": r[2], "embed_model": r[3], "updated_at": r[4]}
            for r in rows
        ]

    def _delete_item(self, memory_id: int) -> dict[str, Any]:
        if not self._db_path or not self._db_path.is_file():
            return {"ok": False, "error": "DB未初期化"}
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM rag_memories WHERE id = ?", (memory_id,))
            conn.commit()
        return {"ok": cur.rowcount > 0, "deleted_id": memory_id}

    def _call_decisions_api(
        self,
        input_text: str,
        questions: dict[str, Any],
        timeout_sec: float,
    ) -> dict[str, Any] | None:
        """
        @title Decisions API 呼び出し（フェイルオープン）
        @description Google 送信前に必ず伏せ字化し、エラー・タイムアウト時は None を返す。
        @param input_text 評価対象の入力テキスト
        @param questions 並列質問スキーマ辞書
        @param timeout_sec HTTP タイムアウト（秒）
        @returns answers 辞書、または失敗時 None
        """
        if not DECISIONS_RAG_ENABLED or not self._api_key:
            return None
        safe_input, _ = _redact_text(input_text)
        payload = json.dumps(
            {
                "model": DECISIONS_MODEL,
                "input": safe_input,
                "questions": questions,
            },
            ensure_ascii=False,
        ).encode("utf-8")
        req = urllib.request.Request(
            DECISIONS_URL,
            data=payload,
            headers={
                "x-goog-api-key": self._api_key,
                "Content-Type": "application/json; charset=utf-8",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            ans = data.get("answers")
            return ans if isinstance(ans, dict) else None
        except Exception as exc:
            logger.debug("hermes-rag-for-gemini decisions skip (fail-open): %s", exc)
            return None

    def _should_save_turn_via_decisions(self, entry: str) -> bool:
        """
        @title sync_turn 保存価値判定（フェイルオープン）
        @description 単なる挨拶やテスト応答のノイズを弾き、将来役立つ知見だけ RAG に残す。
        @param entry 保存候補の Q/A テキスト
        @returns 保存すべきなら True（API 失敗時も安全側で True を返す）
        """
        ans = self._call_decisions_api(
            input_text=f"会話ターン:\n{entry}",
            questions={
                "worth_saving": {
                    "type": "noul",
                    "instructions": (
                        "この会話ターンには、将来の会話で役立つ情報（ユーザーの好み・PC環境・設定・決定事項・手順・"
                        "トラブル解決・進行中プロジェクトなど）が含まれているか？"
                        "単なる挨拶・相槌・動作確認テスト・一時的な雑談だけなら偽。"
                    ),
                }
            },
            timeout_sec=DECISION_SAVE_TIMEOUT_SEC,
        )
        if not ans:
            return True
        prob = float((ans.get("worth_saving") or {}).get("noul") or 0.0)
        if prob < SAVE_WORTH_MIN_PROB:
            logger.debug("hermes-rag-for-gemini sync_turn skipped as noise (prob=%.2f)", prob)
            return False
        return True

    def _rerank_hits_via_decisions(self, query: str, hits: list[dict[str, Any]], top_k: int) -> list[dict[str, Any]]:
        """
        @title prefetch 候補の並列リランキング（フェイルオープン）
        @description Embedding で広めに拾った候補を 1 リクエストで一括再採点し、関連度の高い上位 top_k 件に絞る。
        @param query ユーザーの現在質問
        @param hits Embedding / state.db で拾った候補リスト
        @param top_k 最終返却件数
        @returns リランク後の候補リスト（失敗時は従来スコア順の上位 top_k 件）
        """
        if len(hits) <= 1 or not DECISIONS_RAG_ENABLED or not self._api_key:
            return [h for h in hits if float(h.get("score") or 0.0) >= MIN_SIMILARITY_SCORE][:top_k]

        cand_lines: list[str] = []
        questions: dict[str, Any] = {}
        for idx, h in enumerate(hits):
            snippet = " ".join(str(h.get("content") or "").split())[:240]
            cand_lines.append(f"[候補{idx}] ({h.get('category', 'general')}, {h.get('updated_at', '')}) {snippet}")
            questions[f"m{idx}"] = {
                "type": "noul",
                "instructions": f"候補{idx}は、現在のユーザー質問への回答・提案・過去文脈の把握に直接役立つか？",
            }

        ans = self._call_decisions_api(
            input_text=f"現在のユーザー質問:\n{query[:600]}\n\n候補メモリー一覧:\n" + "\n".join(cand_lines),
            questions=questions,
            timeout_sec=DECISION_RERANK_TIMEOUT_SEC,
        )
        if not ans:
            # フェイルオープン: 従来のコサイン類似度順へそのままフォールバック
            return [h for h in hits if float(h.get("score") or 0.0) >= MIN_SIMILARITY_SCORE][:top_k]

        reranked: list[tuple[float, dict[str, Any]]] = []
        for idx, h in enumerate(hits):
            rel = float((ans.get(f"m{idx}") or {}).get("noul") or 0.0)
            if rel < RERANK_MIN_PROB:
                continue
            orig = float(h.get("score") or 0.0)
            # Decisions の関連確率 (70%) + Embedding 類似度 (30%) で最終順位を決定
            blended = round(0.7 * rel + 0.3 * orig, 3)
            item = dict(h)
            item["score"] = blended
            reranked.append((blended, item))

        reranked.sort(key=lambda x: x[0], reverse=True)
        return [item for _, item in reranked[:top_k]]

    # --- MemoryProvider 必須・フック実装 ---

    def system_prompt_block(self) -> str:
        return (
            "## Long-Term Semantic Memory (hermes-rag-for-gemini)\n"
            "無制限の長期記憶ストア `rag_memory`（Gemini Embedding 2 → 1 フォールバック）が有効です。\n"
            "- 毎ターン自動で関連記憶が `[Recalled Long-Term Memory]` として注入されます。ユーザーから「前に話した」と言われなくても、関連する好み・環境・過去の文脈を先回りして自然に回答や提案へ活かしてください。\n"
            "- 相談・おすすめ・作業依頼を受けた時、過去の好みや関連プロジェクトが役立ちそうであれば、言われなくても自発的に `rag_memory(action='search')` を引いてから回答してください。\n"
            "- 今進行中の短い現役メモは `memory` ツール（MEMORY.md）へ、残すべき知見や決定理由は `rag_memory(action='save')` へ保存してください。"
        )

    def prefetch(self, query: str, *, session_id: str = "") -> str:
        """毎ターン開始前に、質問文と意味的に近い長期記憶を最大 5 件自動注入する（Decisions API リランク対応）。"""
        if not query or not query.strip():
            return ""
        q = query.strip()
        try:
            raw_hits = self._search_items(q, top_k=RERANK_CANDIDATES, min_score=RERANK_PRE_MIN_SCORE)
            hits = self._rerank_hits_via_decisions(q, raw_hits, top_k=DEFAULT_TOP_K)
        except Exception as exc:
            logger.warning("hermes-rag-for-gemini prefetch failed: %s", exc)
            return ""
        if not hits:
            return ""

        lines = ["[Recalled Long-Term Memory (hermes-rag-for-gemini)]"]
        total_len = len(lines[0])
        for h in hits:
            line = f"- (#{h['id']} [{h['category']}] {h['updated_at']} / score={h['score']}) {h['content']}"
            if total_len + len(line) > MAX_PREFETCH_CHARS:
                break
            lines.append(line)
            total_len += len(line) + 1
        return "\n".join(lines)

    def on_memory_write(self, action: str, target: str, content: str, metadata: dict[str, Any] | None = None) -> None:
        """案A: MEMORY.md / USER.md への書き込みを非同期で rag_memory.db へ自動ミラー保存する。"""
        if action not in ("add", "replace") or not content or not content.strip():
            return
        if self._agent_context != "primary":
            return

        def _mirror() -> None:
            try:
                self._save_item(content.strip(), category=f"mirror:{target or 'memory'}")
            except Exception as exc:
                logger.warning("hermes-rag-for-gemini on_memory_write mirror failed: %s", exc)

        t = spawn_context_thread(_mirror, name="hermes-rag-mirror")
        t.start()

    def sync_turn(self, user_content: str, assistant_content: str, *, session_id: str = "", messages: Any = None) -> None:
        """案B: 意味のある会話ターンを非同期で rag_memory.db へ自動蓄積する（応答速度には影響しない）。"""
        if self._agent_context != "primary":
            return
        u_txt = (user_content or "").strip()
        a_txt = (assistant_content or "").strip()
        # 単なる挨拶や極端な短文（ユーザー8文字未満 かつ AI回答25文字未満）はノイズ防止のためスキップ
        if not u_txt or not a_txt:
            return
        if len(u_txt) < 8 and len(a_txt) < 25:
            return
        # 1エントリが肥大化しないよう要点を切り出し
        u_clip = u_txt[:300] + ("…" if len(u_txt) > 300 else "")
        a_clip = a_txt[:500] + ("…" if len(a_txt) > 500 else "")
        entry = f"Q: {u_clip}\nA: {a_clip}"

        def _sync() -> None:
            try:
                if not self._should_save_turn_via_decisions(entry):
                    return
                self._save_item(entry, category="chat_turn")
            except Exception as exc:
                logger.warning("hermes-rag-for-gemini sync_turn failed: %s", exc)

        if self._sync_thread and self._sync_thread.is_alive():
            self._sync_thread.join(timeout=3.0)
        self._sync_thread = spawn_context_thread(_sync, name="hermes-rag-sync")
        self._sync_thread.start()

    def get_tool_schemas(self) -> list[dict[str, Any]]:
        return [
            {
                "name": "rag_memory",
                "description": (
                    "無制限の長期意味検索メモリー（Gemini Embedding 2 / 1 + SQLite）を操作する。"
                    "action='save' で保存、'search' で意味検索、'list' で一覧表示、'delete' でID削除（削除前は必ずユーザー許可を得ること）。"
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "action": {
                            "type": "string",
                            "enum": ["save", "search", "list", "delete"],
                            "description": "実行する操作",
                        },
                        "content": {
                            "type": "string",
                            "description": "action='save' 時に保存する記憶の本文（簡潔な日本語）",
                        },
                        "category": {
                            "type": "string",
                            "description": "カテゴリ名（例: decision, project, tech, preference, general）",
                        },
                        "query": {
                            "type": "string",
                            "description": "action='search' 時の検索クエリ",
                        },
                        "memory_id": {
                            "type": "integer",
                            "description": "action='delete' 時の対象ID",
                        },
                        "top_k": {
                            "type": "integer",
                            "description": "search / list 時の最大件数（既定: 5 / 20）",
                        },
                    },
                    "required": ["action"],
                },
            }
        ]

    def handle_tool_call(self, tool_name: str, args: dict[str, Any], **kwargs: Any) -> str:
        if tool_name != "rag_memory":
            return json.dumps({"ok": False, "error": f"Unknown tool: {tool_name}"}, ensure_ascii=False)
        action = str(args.get("action", "")).strip().lower()
        if action == "save":
            res = self._save_item(str(args.get("content", "")), str(args.get("category", "general")))
            return json.dumps(res, ensure_ascii=False)
        if action == "search":
            top_k = int(args.get("top_k") or DEFAULT_TOP_K)
            q = str(args.get("query", ""))
            hits = self._search_items(q, top_k=top_k, min_score=0.25)
            # rag_memory.db で件数が少ない場合は state.db（過去会話ログ）も日本語部分一致で横断検索
            if len(hits) < top_k:
                past_hits = self._search_state_db(q, limit=top_k - len(hits))
                hits.extend(past_hits)
            return json.dumps({"ok": True, "count": len(hits), "results": hits}, ensure_ascii=False)
        if action == "list":
            limit = int(args.get("top_k") or 20)
            items = self._list_items(limit=limit)
            return json.dumps({"ok": True, "count": len(items), "items": items}, ensure_ascii=False)
        if action == "delete":
            mid = args.get("memory_id")
            if mid is None:
                return json.dumps({"ok": False, "error": "memory_id が必要です"}, ensure_ascii=False)
            return json.dumps(self._delete_item(int(mid)), ensure_ascii=False)
        return json.dumps({"ok": False, "error": f"Unsupported action: {action}"}, ensure_ascii=False)

    def get_config_schema(self) -> list[dict[str, Any]]:
        return [
            {
                "key": "api_key",
                "description": "Google AI Studio API Key (for Gemini Embedding 2 / 1)",
                "secret": True,
                "required": True,
                "env_var": "GEMINI_API_KEY",
                "url": "https://aistudio.google.com/apikey",
            }
        ]

    def save_config(self, values: dict[str, Any], hermes_home: str) -> None:
        return None


def register(ctx: Any) -> None:
    """Hermes のメモリープラグイン検出エントリポイント。"""
    ctx.register_memory_provider(GeminiRagMemoryProvider())
