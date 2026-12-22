#!/usr/bin/env python3
"""Omni v6 全链路 Trace 脱敏持久化存储（事后回放与可观测底座）。

设计原则：
- 零信任 R14：落盘前递归剥离 confirm_token 及一切密钥/凭证字段，绝不持久化写令牌；
- 原子写入：写 .tmp 后 os.replace，避免并发读到半截 JSON；
- 有界磁盘：滚动保留最近 MAX_TRACES 条记录，防止小内存/小磁盘环境增长失控；
- 路径安全：trace_id 严格白名单正则校验，杜绝路径穿越；
- 故障隔离：落盘失败静默降级，绝不阻断主问答链路。
"""
import json
import os
import re
import threading
import time

from .. import config as cfgmod

MAX_TRACES = 100
TRACE_ID_RE = re.compile(r"^tr_[0-9]{10,16}_[0-9a-f]{4,16}$")

_DROP_KEYS = frozenset({
    "confirm_token", "api_key", "apikey", "password", "passwd",
    "secret", "authorization", "cookie", "access_token", "refresh_token",
})
_MASK_KEYS = frozenset({"token"})

_LOCK = threading.Lock()


def traces_dir():
    """动态读取当前数据目录下的 traces 子目录（兼容测试动态切换 DATA_DIR）。"""
    return os.path.join(cfgmod.data_dir(), "traces")


def sanitize_stage_payload(val, _depth=0, max_str=1600, max_list=40):
    """递归脱敏：剥离 confirm_token/密钥字段，裁剪超大文本与集合。"""
    if _depth > 8:
        return "..."
    if val is None or isinstance(val, (bool, int, float)):
        return val
    if isinstance(val, str):
        return val if len(val) <= max_str else (val[:max_str] + "…")
    if isinstance(val, dict):
        out = {}
        for idx, (k, v) in enumerate(val.items()):
            if idx >= 40:
                out["_truncated_keys"] = len(val) - idx
                break
            ks = str(k)
            kl = ks.lower()
            if kl in _DROP_KEYS:
                continue
            if kl in _MASK_KEYS:
                out[ks] = "***" if v else ""
                continue
            out[ks] = sanitize_stage_payload(v, _depth + 1, max_str=max_str, max_list=max_list)
        return out
    if isinstance(val, (list, tuple)):
        items = [sanitize_stage_payload(x, _depth + 1, max_str=max_str, max_list=max_list)
                 for x in val[:max_list]]
        if len(val) > max_list:
            items.append({"_truncated_items": len(val) - max_list})
        return items
    return str(val)[:max_str]


def _summarize_drafts(drafts):
    out = []
    for p in (drafts or [])[:6]:
        if not isinstance(p, dict):
            continue
        bills = []
        for b in (p.get("bills") or [])[:6]:
            if not isinstance(b, dict):
                continue
            d = b.get("draft") if isinstance(b.get("draft"), dict) else {}
            pr = b.get("preview") if isinstance(b.get("preview"), dict) else {}
            bills.append({
                "biz": str(d.get("biz") or ""),
                "party": str(d.get("party") or ""),
                "depot": str(d.get("depot") or ""),
                "total": pr.get("total", 0),
                "items_count": len(d.get("items") or []),
            })
        out.append({"batch_id": str(p.get("batch_id") or ""), "bills": bills})
    return out


def _summarize_actions(actions):
    out = []
    for item in (actions or [])[:8]:
        if not isinstance(item, dict):
            continue
        ad = item.get("action_draft") if isinstance(item.get("action_draft"), dict) else item
        if not isinstance(ad, dict):
            continue
        out.append({
            "kind": str(ad.get("kind") or ""),
            "domain": str(ad.get("domain") or ""),
            "risk": str(ad.get("risk") or "L1"),
            "title": str(ad.get("title") or ad.get("kind") or "")[:120],
            "summary": str(ad.get("summary") or "")[:240],
        })
    return out


def _lean_steps(steps):
    out = []
    for s in (steps or [])[:30]:
        if not isinstance(s, dict):
            continue
        rec = {}
        for k in ("tool", "ok", "latency_ms", "thought", "note", "correction", "error",
                  "step", "span_id", "domain"):
            if s.get(k) is not None:
                rec[k] = sanitize_stage_payload(s.get(k), max_str=800)
        if isinstance(s.get("args"), dict):
            rec["args"] = sanitize_stage_payload(s.get("args"), max_str=200, max_list=8)
        if s.get("observation") is not None:
            obs = sanitize_stage_payload(s.get("observation"), max_str=400, max_list=10)
            try:
                if len(json.dumps(obs, ensure_ascii=False, default=str)) <= 2400:
                    rec["observation"] = obs
                else:
                    rec["observation"] = {"_preview": json.dumps(obs, ensure_ascii=False, default=str)[:800] + "…"}
            except Exception:
                pass
        out.append(rec)
    return out


def _extract_domains(trace_dict, result_dict):
    domains = []
    route = (trace_dict or {}).get("route") or {}
    for d in (route.get("domains") or []):
        if d and d not in domains:
            domains.append(str(d))
    if not domains and route.get("domain"):
        domains.append(str(route.get("domain")))
    plan = (trace_dict or {}).get("plan") or (result_dict or {}).get("plan") or {}
    for st in (plan.get("steps") or []):
        d = (st or {}).get("domain")
        if d and d not in domains:
            domains.append(str(d))
    for sp in ((trace_dict or {}).get("spans") or []):
        d = (sp or {}).get("domain")
        if d and d not in domains:
            domains.append(str(d))
    return domains


def _summary_of(rec):
    req = rec.get("request") or {}
    route = rec.get("route") or {}
    meta = rec.get("meta") or {}
    domains = rec.get("domains") or _extract_domains(rec, rec)
    steps = rec.get("steps") or []
    tool_calls = rec.get("tool_calls") or []
    return {
        "trace_id": rec.get("trace_id", ""),
        "started_at": rec.get("started_at", 0),
        "total_ms": rec.get("total_ms", 0),
        "text": str(req.get("text") or "")[:160],
        "mode": str(meta.get("mode") or route.get("mode") or "single"),
        "domains": domains,
        "route": str(rec.get("route_name") or route.get("source") or ""),
        "ok": bool(rec.get("ok", True)),
        "grounded": bool(rec.get("grounded", True)),
        "fsm_state": str(rec.get("fsm_state") or ""),
        "step_count": len(steps),
        "tool_count": len(tool_calls) or sum(1 for s in steps if s.get("tool")),
        "answer_preview": str(rec.get("answer") or "")[:140],
    }


def _prune_old(tdir):
    try:
        names = [n for n in os.listdir(tdir) if n.endswith(".json") and TRACE_ID_RE.match(n[:-5])]
        if len(names) <= MAX_TRACES:
            return
        # 文件名含毫秒时间戳 tr_<ms>_<hex>.json，按字典序即可稳定排序（旧在前）
        names.sort()
        for old in names[:-MAX_TRACES]:
            try:
                os.remove(os.path.join(tdir, old))
            except OSError:
                pass
    except OSError:
        pass


def save_trace(trace_dict, result_dict=None, timeline=None):
    """原子保存一条完整脱敏的 Trace 回放快照。失败返回 None，永不抛异常。"""
    if not isinstance(trace_dict, dict):
        return None
    tid = str(trace_dict.get("trace_id") or "").strip()
    if not TRACE_ID_RE.match(tid):
        return None
    res = result_dict if isinstance(result_dict, dict) else {}
    meta_raw = res.get("meta") if isinstance(res.get("meta"), dict) else {}
    meta_keep = {}
    for k in ("model", "mode", "router_ms", "planner_ms", "steps_ms", "waves",
              "tools_injected", "tools_injected_names", "llm_calls",
              "escalations", "escalated_from", "budget_exhausted",
              "architecture", "deferred_tools_loaded", "matched_skill", "matched_memories"):
        if k in meta_raw:
            meta_keep[k] = sanitize_stage_payload(meta_raw.get(k), max_str=200, max_list=32)

    rec = {
        "trace_id": tid,
        "started_at": trace_dict.get("started_at") or round(time.time(), 3),
        "total_ms": int(trace_dict.get("total_ms") or 0),
        "ok": bool(res.get("ok", True)),
        "grounded": bool(res.get("grounded", True)),
        "fsm_state": str(res.get("fsm_state") or ((trace_dict.get("fsm") or {}).get("state")) or ""),
        "route_name": str(res.get("route") or ""),
        "request": sanitize_stage_payload(trace_dict.get("request") or {}, max_str=400),
        "route": sanitize_stage_payload(trace_dict.get("route") or {}, max_str=300),
        "domains": _extract_domains(trace_dict, res),
        "plan": sanitize_stage_payload(trace_dict.get("plan") or res.get("plan"), max_str=300),
        "spans": sanitize_stage_payload(trace_dict.get("spans") or [], max_str=300, max_list=20),
        "tool_calls": sanitize_stage_payload(trace_dict.get("tool_calls") or [], max_str=300, max_list=40),
        "verifications": sanitize_stage_payload(trace_dict.get("verifications") or [], max_str=300, max_list=20),
        "degradations": sanitize_stage_payload(trace_dict.get("degradations") or [], max_str=300, max_list=20),
        "budget": sanitize_stage_payload(trace_dict.get("budget"), max_str=200),
        "fsm": sanitize_stage_payload(trace_dict.get("fsm"), max_str=200),
        "tokens": sanitize_stage_payload(res.get("tokens") or {}, max_str=100),
        "meta": meta_keep,
        "steps": _lean_steps(res.get("steps")),
        "answer": str(res.get("answer") or res.get("message") or "")[:4000],
        "warnings": sanitize_stage_payload(res.get("warnings") or [], max_str=240, max_list=10),
        "clarifications": sanitize_stage_payload(res.get("clarifications") or [], max_str=400, max_list=6),
        "drafts_summary": _summarize_drafts(res.get("drafts")),
        "actions_summary": _summarize_actions(res.get("actions")),
        "drafts_count": int(res.get("drafts_count") or len(res.get("drafts") or [])),
        "actions_count": int(res.get("actions_count") or len(res.get("actions") or [])),
        "clarifications_count": int(res.get("clarifications_count") or len(res.get("clarifications") or [])),
        "timeline": sanitize_stage_payload(list(timeline or [])[:120], max_str=600, max_list=30),
    }
    rec = sanitize_stage_payload(rec, max_str=4000, max_list=120)

    try:
        tdir = traces_dir()
        os.makedirs(tdir, exist_ok=True)
        path = os.path.join(tdir, tid + ".json")
        tmp = path + ".tmp"
        with _LOCK:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(rec, f, ensure_ascii=False, default=str)
            os.replace(tmp, path)
            _prune_old(tdir)
        return _summary_of(rec)
    except Exception:
        return None


def list_traces(limit=30):
    """按最新优先返回持久化 Trace 摘要列表。"""
    try:
        lim = min(max(int(limit), 1), MAX_TRACES)
    except (TypeError, ValueError):
        lim = 30
    tdir = traces_dir()
    if not os.path.isdir(tdir):
        return []
    try:
        names = [n for n in os.listdir(tdir) if n.endswith(".json") and TRACE_ID_RE.match(n[:-5])]
    except OSError:
        return []
    names.sort(reverse=True)
    out = []
    for name in names[:lim]:
        path = os.path.join(tdir, name)
        try:
            with open(path, "r", encoding="utf-8") as f:
                rec = json.load(f)
            if isinstance(rec, dict):
                out.append(_summary_of(rec))
        except Exception:
            continue
    return out


def get_trace(trace_id):
    """按 trace_id 读取单条完整脱敏 Trace 记录；非法或不存在返回 None。"""
    tid = str(trace_id or "").strip()
    if not TRACE_ID_RE.match(tid):
        return None
    path = os.path.join(traces_dir(), tid + ".json")
    if not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            rec = json.load(f)
        return rec if isinstance(rec, dict) else None
    except Exception:
        return None
