#!/usr/bin/env python3
"""三层记忆 · L3 按需历史会话检索（SQLite FTS5 + 中文 LIKE 兜底）。

设计要点：
- 零常驻 Token 成本：平时不注入上下文，仅当用户提及「上次」「之前」「上周聊过」或需要
  回查历史对话结论时，由模型主动调用 `session_search` 工具检索；
- 纯标准库 `sqlite3`：存储在 `app/data/session_index.db`，每次 `conversations.upsert()`
  或 `delete()` 自动增量同步；
- 中文友好：优先尝试 FTS5（trigram / unicode61），并用 `LIKE` 精确子串兜底，确保
  短中文关键词（如「张记」「可乐」「3500」）100% 可命中。
"""
import os
import re
import sqlite3
import threading
import time

from . import config as cfgmod

_LOCK = threading.Lock()


def _db_path():
    return os.path.join(cfgmod.data_dir(), "session_index.db")


def _connect():
    path = _db_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    conn = sqlite3.connect(path, timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS session_messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            login TEXT NOT NULL,
            conv_id TEXT NOT NULL,
            title TEXT NOT NULL,
            turn_idx INTEGER NOT NULL,
            role TEXT NOT NULL,
            content TEXT NOT NULL,
            updated_ms INTEGER NOT NULL
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_sm_login_conv ON session_messages(login, conv_id)"
    )
    try:
        conn.execute(
            """
            CREATE VIRTUAL TABLE IF NOT EXISTS session_fts USING fts5(
                content, title, login UNINDEXED, conv_id UNINDEXED,
                role UNINDEXED, updated_ms UNINDEXED,
                tokenize='unicode61'
            )
            """
        )
    except sqlite3.OperationalError:
        pass
    return conn


def _has_fts(conn):
    row = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='session_fts'"
    ).fetchone()
    return row is not None


def index_conversation(login, conv_id, title, turns, updated_ms=None):
    """增量重建单个会话的索引记录。"""
    lg = str(login or "local").strip().lower() or "local"
    cid = str(conv_id or "").strip()
    if not cid:
        return
    ttl = str(title or "未命名对话").strip()[:80]
    ts = int(updated_ms or int(time.time() * 1000))
    rows = []
    for idx, t in enumerate(turns or []):
        if not isinstance(t, dict):
            continue
        kind = t.get("kind")
        if kind == "user":
            txt = str(t.get("text") or "").strip()
            if txt:
                rows.append((lg, cid, ttl, idx, "user", txt[:2000], ts))
        elif kind == "answer":
            txt = str(t.get("answer") or "").strip()
            if txt:
                rows.append((lg, cid, ttl, idx, "assistant", txt[:3000], ts))

    with _LOCK:
        conn = _connect()
        try:
            conn.execute("DELETE FROM session_messages WHERE login=? AND conv_id=?", (lg, cid))
            if _has_fts(conn):
                conn.execute("DELETE FROM session_fts WHERE login=? AND conv_id=?", (lg, cid))
            if rows:
                conn.executemany(
                    "INSERT INTO session_messages(login, conv_id, title, turn_idx, role, content, updated_ms) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    rows,
                )
                if _has_fts(conn):
                    conn.executemany(
                        "INSERT INTO session_fts(content, title, login, conv_id, role, updated_ms) "
                        "VALUES (?, ?, ?, ?, ?, ?)",
                        [(r[5], r[2], r[0], r[1], r[4], r[6]) for r in rows],
                    )
            conn.commit()
        finally:
            conn.close()


def delete_conversation(login, conv_id):
    lg = str(login or "local").strip().lower() or "local"
    cid = str(conv_id or "").strip()
    if not cid:
        return
    with _LOCK:
        conn = _connect()
        try:
            conn.execute("DELETE FROM session_messages WHERE login=? AND conv_id=?", (lg, cid))
            if _has_fts(conn):
                conn.execute("DELETE FROM session_fts WHERE login=? AND conv_id=?", (lg, cid))
            conn.commit()
        finally:
            conn.close()


def _snippet(text, terms, radius=90):
    s = str(text or "").replace("\n", " ").strip()
    if len(s) <= radius * 2:
        return s
    low = s.lower()
    pos = -1
    for t in terms:
        i = low.find(t.lower())
        if i >= 0:
            pos = i
            break
    if pos < 0:
        return s[: radius * 2] + "…"
    start = max(0, pos - radius)
    end = min(len(s), pos + radius)
    return ("…" if start > 0 else "") + s[start:end] + ("…" if end < len(s) else "")


def search_sessions(query, login=None, limit=5):
    """按关键词检索当前用户的历史对话片段（FTS5 + 中文 LIKE 兜底）。"""
    q = str(query or "").strip()
    if not q:
        return {"ok": False, "message": "请输入检索关键词", "hits": []}
    lg = str(login or cfgmod.current_request_user() or "local").strip().lower() or "local"
    lim = min(max(int(limit or 5), 1), 10)
    terms = [t for t in re.split(r"[\s,，、;；]+", q) if len(t) >= 1][:5]
    if not terms:
        terms = [q]

    hits = []
    seen = set()
    with _LOCK:
        conn = _connect()
        try:
            # 1) FTS5 快速检索
            if _has_fts(conn):
                fts_q = " OR ".join('"' + t.replace('"', '""') + '"' for t in terms)
                try:
                    cur = conn.execute(
                        "SELECT conv_id, title, role, content, updated_ms "
                        "FROM session_fts WHERE login=? AND session_fts MATCH ? "
                        "ORDER BY updated_ms DESC LIMIT ?",
                        (lg, fts_q, lim * 2),
                    )
                    for r in cur.fetchall():
                        key = (r["conv_id"], r["role"], r["content"][:40])
                        if key in seen:
                            continue
                        seen.add(key)
                        hits.append({
                            "conv_id": r["conv_id"],
                            "title": r["title"],
                            "role": r["role"],
                            "snippet": _snippet(r["content"], terms),
                            "updated_at": time.strftime("%Y-%m-%d %H:%M", time.localtime(r["updated_ms"] / 1000.0)) if r["updated_ms"] else "",
                        })
                        if len(hits) >= lim:
                            break
                except sqlite3.OperationalError:
                    pass

            # 2) 中文子串 LIKE 兜底（弥补 unicode61 对无空格中文短语的分词局限）
            if len(hits) < lim:
                like_clauses = " OR ".join("(content LIKE ? OR title LIKE ?)" for _ in terms)
                params = [lg]
                for t in terms:
                    pat = f"%{t}%"
                    params.extend([pat, pat])
                params.append(lim * 2)
                cur = conn.execute(
                    f"SELECT conv_id, title, role, content, updated_ms "
                    f"FROM session_messages WHERE login=? AND ({like_clauses}) "
                    f"ORDER BY updated_ms DESC LIMIT ?",
                    params,
                )
                for r in cur.fetchall():
                    key = (r["conv_id"], r["role"], r["content"][:40])
                    if key in seen:
                        continue
                    seen.add(key)
                    hits.append({
                        "conv_id": r["conv_id"],
                        "title": r["title"],
                        "role": r["role"],
                        "snippet": _snippet(r["content"], terms),
                        "updated_at": time.strftime("%Y-%m-%d %H:%M", time.localtime(r["updated_ms"] / 1000.0)) if r["updated_ms"] else "",
                    })
                    if len(hits) >= lim:
                        break
        finally:
            conn.close()

    return {"ok": True, "query": q, "count": len(hits), "hits": hits}
