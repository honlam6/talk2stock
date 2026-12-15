#!/usr/bin/env python3
"""结构化业务规则记忆（v7 Business Memory）。

定位：
- 与 `core/habits.py`（提交后自动沉淀的默认仓/历史价统计）互补；
- 专门持久化老板/业务员显式约定或高频业务规则，按 4 类管理：
  - `party_rule`     往来单位约定（账期、结算方式、默认仓、配送偏好）
  - `material_alias` 商品别称/规格映射（如「大瓶可乐 = 可口可乐2L」）
  - `price_policy`   价格/折扣策略（如「老客户九五折」「张记月结不收现金」）
  - `ops_pref`       通用经营口径与汇报偏好（如「金额默认按万元展示」）
- 单核 Agent 每次执行前仅按关键词/主体检索最相关规则（≤6 条、≤520 字）注入动态上下文，
  既不污染 Prefix Cache，又保证跨会话记住企业专属规则。
"""
import json
import os
import re
import threading
import time
import uuid

from . import config as cfgmod

CATEGORIES = {
    "party_rule": "往来约定",
    "material_alias": "商品别称",
    "price_policy": "价格策略",
    "ops_pref": "经营偏好",
}
VALID_CATEGORIES = set(CATEGORIES.keys())
MAX_MEMORIES = 200

_LOCK = threading.Lock()


def _store_path():
    return os.path.join(cfgmod.data_dir(), "business_memory.json")


def _load_unlocked():
    path = _store_path()
    if not os.path.isfile(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f)
        if isinstance(raw, dict):
            items = raw.get("items") or []
        elif isinstance(raw, list):
            items = raw
        else:
            items = []
        return [x for x in items if isinstance(x, dict) and x.get("id") and x.get("rule")]
    except Exception:
        return []


def _save_unlocked(items):
    path = _store_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp.%d" % os.getpid()
    payload = {"version": 1, "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"), "items": items[-MAX_MEMORIES:]}
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def _extract_keywords(subject, rule, extra=None):
    kws = []
    seen = set()

    def _add(tok):
        s = str(tok or "").strip()
        if len(s) >= 2 and s.lower() not in seen:
            seen.add(s.lower())
            kws.append(s)

    for k in (extra or []):
        _add(k)
    if subject and subject not in ("全局", "通用", "全部"):
        _add(subject)
    # 抽出中文词组或英文/数字标识
    for m in re.findall(r"[\u4e00-\u9fff]{2,8}|[A-Za-z0-9_-]{2,20}", str(rule or "")):
        if m in ("默认", "以后", "优先", "如果", "需要", "统一", "不要", "可以", "应该", "必须"):
            continue
        _add(m)
        if len(kws) >= 10:
            break
    return kws


def list_memories(category=None, query=None):
    """列出业务规则记忆，支持按类别或关键字过滤（最新更新在前）。"""
    cat = str(category or "").strip()
    q = str(query or "").strip().lower()
    with _LOCK:
        items = _load_unlocked()
    out = []
    for it in reversed(items):
        if cat and it.get("category") != cat:
            continue
        if q:
            hay = " ".join([
                str(it.get("subject") or ""),
                str(it.get("rule") or ""),
                " ".join(str(k) for k in (it.get("keywords") or [])),
            ]).lower()
            if q not in hay:
                continue
        rec = dict(it)
        rec["category_label"] = CATEGORIES.get(rec.get("category") or "ops_pref", "经营偏好")
        out.append(rec)
    return out


def save_memory(rule, category="ops_pref", subject="", keywords=None, source="manual", mem_id=None):
    """新增或更新一条业务规则记忆（相同 category+subject+rule 自动去重）。"""
    rule_txt = str(rule or "").strip()
    if not rule_txt:
        return {"ok": False, "message": "规则内容不能为空"}
    if len(rule_txt) > 300:
        rule_txt = rule_txt[:300]
    cat = str(category or "ops_pref").strip()
    if cat not in VALID_CATEGORIES:
        cat = "ops_pref"
    subj = str(subject or "").strip()[:40] or ("全局" if cat == "ops_pref" else "")
    kws = _extract_keywords(subj, rule_txt, extra=keywords if isinstance(keywords, list) else None)
    now = time.strftime("%Y-%m-%d %H:%M:%S")

    with _LOCK:
        items = _load_unlocked()
        target = None
        if mem_id:
            for it in items:
                if it.get("id") == mem_id:
                    target = it
                    break
        if target is None:
            for it in items:
                if it.get("category") == cat and it.get("subject") == subj and it.get("rule") == rule_txt:
                    target = it
                    break
        if target is not None:
            target["category"] = cat
            target["subject"] = subj
            target["rule"] = rule_txt
            target["keywords"] = kws
            target["updated_at"] = now
            saved = dict(target)
            created = False
        else:
            saved = {
                "id": "mem_" + uuid.uuid4().hex[:8],
                "category": cat,
                "subject": subj,
                "rule": rule_txt,
                "keywords": kws,
                "source": str(source or "manual")[:24],
                "hit_count": 0,
                "created_at": now,
                "updated_at": now,
            }
            items.append(saved)
            created = True
        _save_unlocked(items)

    saved["category_label"] = CATEGORIES.get(saved["category"], "经营偏好")
    return {"ok": True, "created": created, "item": saved}


def delete_memory(mem_id):
    """按 ID 删除一条业务规则记忆。"""
    mid = str(mem_id or "").strip()
    if not mid:
        return {"ok": False, "message": "缺少记忆 ID"}
    with _LOCK:
        items = _load_unlocked()
        kept = [it for it in items if it.get("id") != mid]
        if len(kept) == len(items):
            return {"ok": False, "message": f"未找到记忆 {mid}"}
        _save_unlocked(kept)
    return {"ok": True, "deleted_id": mid}


def match_memory_for_prompt(text, limit=6, max_chars=520):
    """按当前问句检索最相关的业务规则，返回 (matched_items, formatted_block)。

    匹配策略：
    - 显式命中 `subject`（非「全局」）得 +10 分；
    - 命中 `keywords` 每个 +3 分；
    - `ops_pref` 且 subject 为「全局/通用/空」作为默认偏好得 +1 分（始终可用但排在实体规则后）。
    """
    q = str(text or "").strip().lower()
    with _LOCK:
        items = _load_unlocked()
        if not items:
            return [], ""
        scored = []
        for it in items:
            score = 0
            subj = str(it.get("subject") or "").strip()
            subj_l = subj.lower()
            if subj and subj not in ("全局", "通用", "全部") and subj_l in q:
                score += 10
            for kw in (it.get("keywords") or []):
                kl = str(kw or "").strip().lower()
                if len(kl) >= 2 and kl in q:
                    score += 3
            if it.get("category") == "ops_pref" and subj in ("", "全局", "通用", "全部"):
                score += 1
            if score > 0:
                scored.append((score, it))
        if not scored:
            return [], ""
        scored.sort(key=lambda x: (-x[0], str(x[1].get("updated_at") or "")), reverse=False)
        chosen = []
        used_chars = 0
        lines = []
        for _sc, it in scored[: max(1, int(limit or 6))]:
            cat_label = CATEGORIES.get(it.get("category") or "ops_pref", "经营偏好")
            subj = str(it.get("subject") or "").strip()
            prefix = f"[{cat_label}{('·' + subj) if subj and subj != '全局' else ''}] "
            line = f"- {prefix}{it.get('rule')}"
            if used_chars + len(line) > max_chars and chosen:
                break
            lines.append(line)
            used_chars += len(line)
            it["hit_count"] = int(it.get("hit_count") or 0) + 1
            rec = dict(it)
            rec["category_label"] = cat_label
            chosen.append(rec)
        # 轻量回写命中次数（静默失败不影响主流程）
        try:
            _save_unlocked(items)
        except Exception:
            pass
    if not lines:
        return [], ""
    block = "# 企业专属业务规则记忆（执行与答复须优先遵循）\n" + "\n".join(lines)
    return chosen, block
