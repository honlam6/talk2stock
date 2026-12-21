#!/usr/bin/env python3
"""问答会话持久化：ChatGPT / DeepSeek 风格侧栏的数据层。

按登录用户分文件：app/data/conversations/<sha1(login)[:16]>.json
文档结构：{"active": "<id>", "items": [{"id","title","created","updated","turns": [...]}]}
turns 与前端 ask.html 的形状一致（kind=user|answer，含 steps / drafts）。

写入时剥离三类内容（存储只留可复读的部分）：
  - 图片 dataUrl（一张几十 KB，刷新后从草稿卡重新取）
  - 草稿 confirm_token（一次性令牌，刷新后由 /api/sheet/resolve 重签）
  - 超长文本（单条消息与单会话设上限，防止把 2GB 小机器磁盘打满）

纯标准库；服务是单进程多线程，用模块级锁串行化读写。
"""
import hashlib
import json
import os
import secrets
import threading
import time

from . import config as cfgmod

#: 显式覆盖（测试用）；为 None 时动态跟随 cfgmod.data_dir()。
#: 不能写死成模块常量——否则测试隔离（patch cfgmod.data_dir）时会话仍会写进真实数据目录。
CONV_DIR = None


def _conv_dir():
    return CONV_DIR or os.path.join(cfgmod.data_dir(), "conversations")

MAX_ITEMS = 60       # 每用户保留的会话数（超出淘汰最久未更新的）
MAX_TURNS = 200      # 单会话保留的消息条数（超出保留最近）
MAX_TITLE = 40
MAX_TEXT = 4000      # 单条用户消息
MAX_ANSWER = 8000    # 单条回答
MAX_DRAFT_JSON = 20000

_lock = threading.Lock()


def _user_key(login):
    login = (login or "local").strip().lower() or "local"
    return hashlib.sha1(login.encode("utf-8")).hexdigest()[:16]


def _path(login):
    return os.path.join(_conv_dir(), _user_key(login) + ".json")


def _new_id():
    return "c%d%s" % (int(time.time() * 1000), secrets.token_hex(3))


def _clip(v, n):
    s = v if isinstance(v, str) else ("" if v is None else str(v))
    return s[:n]


def _compact_res(res):
    """保留提交结果核心字段（ok / bill_no / number / message），防重载后已提交草稿复活。"""
    if not isinstance(res, dict):
        return None
    out = {}
    if "ok" in res:
        out["ok"] = bool(res.get("ok"))
    for k in ("bill_no", "number"):
        if res.get(k) not in (None, ""):
            out[k] = _clip(res.get(k), 80)
    if res.get("message") not in (None, ""):
        out["message"] = _clip(res.get("message"), 300)
    return out or None


def _lean_draft(p):
    """草稿载荷瘦身：去掉确认令牌，限制体积；保留 state/res 防重载复活已提交草稿。"""
    if not isinstance(p, dict):
        return None
    bills = []
    for b in (p.get("bills") or [])[:6]:
        if not isinstance(b, dict):
            continue
        preview = dict(b.get("preview") or {})
        preview.pop("confirm_token", None)
        draft = b.get("draft") if isinstance(b.get("draft"), dict) else {}
        item = {
            "draft": draft,
            "preview": preview,
            "attach": [{"path": _clip(a.get("path"), 300), "name": _clip(a.get("name"), 200)}
                       for a in (b.get("attach") or []) if isinstance(a, dict)][:6],
        }
        if b.get("state") not in (None, ""):
            item["state"] = _clip(b.get("state"), 40)
        cres = _compact_res(b.get("res"))
        if cres:
            item["res"] = cres
        bills.append(item)
    out = {
        "batch_id": _clip(p.get("batch_id"), 80),
        "raw_text": _clip(p.get("raw_text"), 2000),
        "meta": p.get("meta") if isinstance(p.get("meta"), dict) else {},
        "bills": bills,
        "attachments": [{"name": _clip(a.get("name"), 200)} for a in (p.get("attachments") or []) if isinstance(a, dict)][:6],
        "clarify": p.get("clarify") if isinstance(p.get("clarify"), dict) else None,
    }
    if p.get("state") not in (None, ""):
        out["state"] = _clip(p.get("state"), 40)
    pres = _compact_res(p.get("res"))
    if pres:
        out["res"] = pres
    try:
        if len(json.dumps(out, ensure_ascii=False)) > MAX_DRAFT_JSON:
            for b in out["bills"]:
                b["preview"] = {k: v for k, v in (b.get("preview") or {}).items()
                                if k in ("total", "warnings", "errors")}
    except (TypeError, ValueError):
        pass
    return out


# --------------------------------------------------------------------------
# Omni v6 · WP-5 U5：纵深令牌剥离 + v6 草稿/澄清/计划持久化
# --------------------------------------------------------------------------
TOKEN_KEYS = ("confirm_token",)
MAX_ACTION_JSON = 6000


def _strip_tokens(obj, _depth=0):
    """递归剥离一切 confirm_token 字段（写盘前强制执行，纵深防御 R14）。"""
    if _depth > 8:
        return obj
    if isinstance(obj, dict):
        return {k: _strip_tokens(v, _depth + 1) for k, v in obj.items() if k not in TOKEN_KEYS}
    if isinstance(obj, list):
        return [_strip_tokens(v, _depth + 1) for v in obj]
    return obj


def _lean_action(a):
    """v6 ActionDraft 瘦身：去令牌 + 裁剪超大快照，保留 state/res 与前端编辑所需最小字段。"""
    if not isinstance(a, dict):
        return None
    out = _strip_tokens(a)
    if "res" in out:
        cres = _compact_res(out.get("res"))
        if cres:
            out["res"] = cres
        else:
            out.pop("res", None)
    for k in ("before", "ops"):
        v = out.get(k)
        if isinstance(v, (dict, list)):
            try:
                if len(json.dumps(v, ensure_ascii=False)) > 2000:
                    out[k] = {"_truncated": True}
            except (TypeError, ValueError):
                out[k] = {"_truncated": True}
    try:
        if len(json.dumps(out, ensure_ascii=False)) > MAX_ACTION_JSON:
            saved_state = out.get("state")
            saved_res = out.get("res")
            for k in ("before", "ops", "payload"):
                out.pop(k, None)
            if saved_state is not None:
                out["state"] = saved_state
            if saved_res is not None:
                out["res"] = saved_res
            out["_truncated"] = True
    except (TypeError, ValueError):
        pass
    return out


def _lean_clarification(c):
    """ClarificationRequest 瘦身：永不携带令牌。"""
    if not isinstance(c, dict):
        return None
    out = _strip_tokens(c)
    out.pop("confirm_token", None)
    return out


def _lean_plan(p):
    """执行计划瘦身：保留 DAG depends_on，最多 6 步。"""
    if not isinstance(p, dict):
        return None
    steps = []
    for st in (p.get("steps") or [])[:6]:
        if not isinstance(st, dict):
            continue
        steps.append({k: st.get(k) for k in ("id", "domain", "mode", "goal", "depends_on",
                                             "optional_condition", "tools") if st.get(k) is not None})
    out = {k: p.get(k) for k in ("mode", "domains", "reason", "source") if p.get(k) is not None}
    out["steps"] = steps
    return _strip_tokens(out)


def _lean_evidence(items):
    """结构化来源证明（provenance）瘦身：仅保留工具名/标签/摘要/成功标记。"""
    if not isinstance(items, list):
        return []
    out = []
    for e in items[:20]:
        if not isinstance(e, dict):
            continue
        tool = _clip(e.get("tool"), 60).strip()
        if not tool:
            continue
        out.append({
            "tool": tool,
            "label": _clip(e.get("label") or tool, 60),
            "summary": _clip(e.get("summary") or "", 160),
            "ok": bool(e.get("ok")),
        })
    return out


def _lean_turn(t):
    if not isinstance(t, dict):
        return None
    kind = t.get("kind")
    if kind == "user":
        out = {"kind": "user", "text": _clip(t.get("text"), MAX_TEXT)}
        files = [{"name": _clip(f.get("name"), 200)} for f in (t.get("files") or []) if isinstance(f, dict)][:6]
        if files:
            out["files"] = files
        return out
    if kind == "answer":
        out = {"kind": "answer", "answer": _clip(t.get("answer"), MAX_ANSWER)}
        for k in ("error", "grounded"):
            if t.get(k) is not None:
                out[k] = bool(t.get(k))
        for k in ("tokens", "elapsed"):
            if isinstance(t.get(k), (int, float)):
                out[k] = t.get(k)
        meta = t.get("meta")
        if isinstance(meta, dict) and meta.get("model"):
            out["meta"] = {"model": _clip(meta.get("model"), 80)}
        if t.get("route"):
            out["route"] = _clip(t.get("route"), 40)
        if t.get("trace_id"):
            out["trace_id"] = _clip(t.get("trace_id"), 64)
        steps = []
        for s in (t.get("steps") or [])[:30]:
            if not isinstance(s, dict):
                continue
            item = {k: s.get(k) for k in ("tool", "ok", "latency_ms", "thought", "correction", "observation")
                    if s.get(k) is not None}
            if "observation" in item:
                try:
                    if len(json.dumps(item["observation"], ensure_ascii=False)) > 3000:
                        item.pop("observation")
                except (TypeError, ValueError):
                    item.pop("observation")
            steps.append(item)
        if steps:
            out["steps"] = steps
        drafts = [d for d in (_lean_draft(p) for p in (t.get("drafts") or [])[:3]) if d]
        if drafts:
            out["drafts"] = drafts
        actions = [x for x in (_lean_action(a) for a in (t.get("actions") or [])[:8]) if x]
        if actions:
            out["actions"] = actions
        slots = []
        for sl in (t.get("action_slots") or [])[:8]:
            if not isinstance(sl, dict):
                continue
            slot = {k: sl.get(k) for k in ("slot_index", "kind", "domain", "status")
                    if sl.get(k) is not None}
            ad = _lean_action(sl.get("action_draft"))
            if ad:
                slot["action_draft"] = ad
            cl = _lean_clarification(sl.get("clarification"))
            if cl:
                slot["clarification"] = cl
            pf = sl.get("partial_failures")
            if isinstance(pf, list) and pf:
                slot["partial_failures"] = _strip_tokens(pf[:4])
            slots.append(slot)
        if slots:
            out["action_slots"] = slots
        clars = [x for x in (_lean_clarification(c) for c in (t.get("clarifications") or [])[:6]) if x]
        if clars:
            out["clarifications"] = clars
        ev = _lean_evidence(t.get("evidence"))
        if ev:
            out["evidence"] = ev
        if t.get("state") not in (None, ""):
            out["state"] = _clip(t.get("state"), 40)
        tres = _compact_res(t.get("res"))
        if tres:
            out["res"] = tres
        plan = _lean_plan(t.get("plan"))
        if plan:
            out["plan"] = plan
        if t.get("need_plan_confirm"):
            out["need_plan_confirm"] = True
        if t.get("source_text"):
            out["source_text"] = _clip(t.get("source_text"), 2000)
        return out
    return None


def _normalize_turns(turns):
    lean = [x for x in (_lean_turn(t) for t in (turns or []) if isinstance(t, dict)) if x]
    return lean[-MAX_TURNS:]


def _empty():
    return {"active": "", "items": []}


def load(login):
    try:
        with open(_path(login), "r", encoding="utf-8") as f:
            doc = json.load(f)
    except (OSError, ValueError):
        return _empty()
    if not isinstance(doc, dict) or not isinstance(doc.get("items"), list):
        return _empty()
    doc.setdefault("active", "")
    return doc


def _save(login, doc):
    os.makedirs(_conv_dir(), exist_ok=True)
    doc = _strip_tokens(doc)          # R14：写盘前强制剥离一切 confirm_token
    tmp = _path(login) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False)
    os.replace(tmp, _path(login))


def _summary(item):
    return {
        "id": item.get("id", ""),
        "title": item.get("title") or "未命名对话",
        "created": item.get("created", 0),
        "updated": item.get("updated", 0),
        "count": len(item.get("turns") or []),
    }


def list_items(login):
    """会话列表（不含消息正文，侧栏渲染用）。"""
    with _lock:
        doc = load(login)
    items = sorted(doc["items"], key=lambda x: x.get("updated", 0), reverse=True)
    return {"active": doc.get("active") or (items[0]["id"] if items else ""),
            "items": [_summary(i) for i in items]}


def get_item(login, cid):
    with _lock:
        doc = load(login)
    for item in doc["items"]:
        if item.get("id") == cid:
            return dict(item)
    return None


def upsert(login, cid, title, turns, activate=True):
    """新建或覆盖一个会话；cid 为空则新建。返回会话摘要。"""
    turns = _strip_tokens(_normalize_turns(turns))
    with _lock:
        doc = load(login)
        now = int(time.time() * 1000)
        item = None
        for it in doc["items"]:
            if cid and it.get("id") == cid:
                item = it
                break
        if item is None:
            item = {"id": cid or _new_id(), "title": "", "created": now, "updated": now, "turns": []}
            doc["items"].append(item)
        if turns:
            item["turns"] = turns
        elif not item.get("turns"):
            item["turns"] = []
        title = _clip(title, MAX_TITLE).strip()
        if title:
            item["title"] = title
        elif not item.get("title"):
            first = next((t.get("text") for t in item["turns"] if t.get("kind") == "user"), "")
            item["title"] = _clip(first, MAX_TITLE).strip() or "未命名对话"
        item["updated"] = now
        if activate:
            doc["active"] = item["id"]
        # 淘汰最久未更新的会话（被淘汰的会话必须同时从检索索引里删掉，否则旧内容仍可被搜到）
        evicted = []
        if len(doc["items"]) > MAX_ITEMS:
            doc["items"].sort(key=lambda x: x.get("updated", 0), reverse=True)
            evicted = [i.get("id") for i in doc["items"][MAX_ITEMS:] if i.get("id")]
            doc["items"] = doc["items"][:MAX_ITEMS]
        _save(login, doc)
        try:
            from . import session_search as ssmod
            ssmod.index_conversation(login, item["id"], item["title"], item["turns"], item["updated"])
            for eid in evicted:
                ssmod.delete_conversation(login, eid)
        except Exception:
            pass
        return _summary(item)


def delete(login, cid):
    with _lock:
        doc = load(login)
        before = len(doc["items"])
        doc["items"] = [i for i in doc["items"] if i.get("id") != cid]
        removed = len(doc["items"]) != before
        if doc.get("active") == cid:
            remaining = sorted(doc["items"], key=lambda x: x.get("updated", 0), reverse=True)
            doc["active"] = remaining[0]["id"] if remaining else ""
        if removed:
            _save(login, doc)
            try:
                from . import session_search as ssmod
                ssmod.delete_conversation(login, cid)
            except Exception:
                pass
        return removed


def rename(login, cid, title):
    with _lock:
        doc = load(login)
        for it in doc["items"]:
            if it.get("id") == cid:
                it["title"] = _clip(title, MAX_TITLE).strip() or it.get("title") or "未命名对话"
                it["updated"] = int(time.time() * 1000)
                _save(login, doc)
                try:   # 改名必须同步检索索引，否则搜新标题查不到、搜旧标题还在
                    from . import session_search as ssmod
                    ssmod.index_conversation(login, cid, it["title"], it.get("turns") or [],
                                             it["updated"])
                except Exception:
                    pass
                return _summary(it)
    return None
