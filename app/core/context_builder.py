#!/usr/bin/env python3
"""Omni v6 精简上下文构建器（WP-3 / R3，ADR-25 / AGENTS.md R12）。

为什么独立成模块：
- v5 每次提问无条件倾倒 80 商品 + 20 仓 + 30 往来 + 10 账户 + 6,714 字全库 MySQL DDL
  （单轮 13K+ token，60–70% 是无用 DDL 与无关主数据）；
- R12 禁止默认全库 DDL 注入、禁止破坏前缀缓存：动态上下文只允许出现在
  `messages[1] (user)`，`messages[0] (system)` 必须 100% 静态；
- 本模块**零 core 依赖**（纯标准库、不 import dbread/llm/erp），可直接离线单测，
  也保证「默认 0 字节 SQL DDL」是结构性保证而不是靠调用方自觉。

输出分段顺序固定（spec/multi-agent-runtime.md §5.2）：
  1. `# 当前日期与默认设置`（今天/本月、默认入/出库仓）
  2. `# 相关主数据参考`（仅本问句 2-gram 预筛命中的 Top-K，~300 字）
  3. `# 当前会话与活跃草稿`（最近 6 轮精简对话 + 活跃 ActionSlot 摘要，**不含令牌**）
"""
import re
import time

DEFAULT_TOP_K = 8
DEFAULT_MAX_MASTER_CHARS = 900
DEFAULT_HISTORY_TURNS = 6
DEFAULT_HISTORY_CHARS = 240

# 令牌类字段一律不得进上下文（R14：令牌永不进模型历史/落盘）
_TOKEN_VALUE_RE = re.compile(r'"[a-z_]*token[a-z_]*"\s*:\s*"[^"]*"', re.I)


def _bigrams(s):
    """与 llm._ngrams 同口径的 2-gram 集合（本模块不依赖 llm，保持零耦合）。"""
    s = (s or "").lower()
    return {s[i:i + 2] for i in range(max(len(s) - 1, 1))} or {s}


def _rank_names(names, text, top_k=DEFAULT_TOP_K):
    """按与问句的 2-gram Jaccard 相关度取 top-K；全不相关返回空（绝不回退全量）。"""
    q = _bigrams(text)
    if not q:
        return []
    scored = []
    for n in names:
        if not n:
            continue
        g = _bigrams(n)
        inter = len(q & g)
        if inter:
            scored.append((inter / len(q | g), n))
    scored.sort(key=lambda x: -x[0])
    return [n for _, n in scored[:top_k]]


def _safe_call(fn, default):
    """主数据读取一律防御式降级：ERP 不可达/异常时返回默认值，绝不抛错。"""
    try:
        out = fn()
    except Exception:
        return default
    return out if out is not None else default


def _fmt_ratio(val):
    try:
        f = float(val)
    except (TypeError, ValueError):
        return ""
    if f <= 0:
        return ""
    return str(int(f)) if abs(f - round(f)) < 1e-6 else ("%.4f" % f).rstrip("0").rstrip(".")


def _unit_display(m, unit_groups_by_id=None):
    """为商品提取简洁的单位与多单位换算描述（兼容 basicUnit / unitGroup / unitName）。"""
    if not isinstance(m, dict):
        return ""
    basic = str(m.get("basicUnit") or m.get("unit") or "").strip()
    other = str(m.get("otherUnit") or m.get("other_unit") or "").strip()
    ratio = m.get("ratio")
    unit_name = str(m.get("unitName") or "").strip()
    ug = m.get("unitGroup") if isinstance(m.get("unitGroup"), dict) else None
    if not ug and unit_groups_by_id and m.get("unitId") not in (None, ""):
        ug = unit_groups_by_id.get(str(m.get("unitId")))
    if isinstance(ug, dict):
        basic = basic or str(ug.get("basicUnit") or "").strip()
        if not other:
            for ukey, rkey in (("otherUnit", "ratio"), ("otherUnitTwo", "ratioTwo"), ("otherUnitThree", "ratioThree")):
                cand_u = str(ug.get(ukey) or "").strip()
                if cand_u:
                    other = cand_u
                    if ratio in (None, "", 0, "0"):
                        ratio = ug.get(rkey)
                    break
    if not other and unit_name:
        mm = re.search(r"^([^/(]+?)\s*/\s*\(\s*([^=]+?)\s*=\s*(\d+(?:\.\d+)?)\s*[^)]*\)", unit_name)
        if mm:
            basic = basic or mm.group(1).strip()
            other = mm.group(2).strip()
            ratio = mm.group(3)
    ratio_txt = _fmt_ratio(ratio)
    try:
        ratio_num = float(ratio) if ratio not in (None, "") else 0.0
    except (TypeError, ValueError):
        ratio_num = 0.0
    if basic and other and ratio_num > 1 and ratio_txt:
        return "单位：%s，1%s=%s%s" % (basic, other, ratio_txt, basic)
    if unit_name and ("/" in unit_name or "=" in unit_name):
        return "单位：%s" % unit_name
    if basic:
        return "单位：%s" % basic
    return ""


def _mat_label(m, unit_groups_by_id=None):
    """商品写法：名字 + 型号整串（多单位商品附带 basicUnit / 换算信息，避免把型号误当单位）。"""
    if not isinstance(m, dict):
        return str(m or "").strip()
    name = str(m.get("name") or "").strip()
    model = str(m.get("model") or "").strip()
    base = f"{name} {model}" if name and model else name
    if not base:
        return ""
    u_info = _unit_display(m, unit_groups_by_id=unit_groups_by_id)
    return f"{base}（{u_info}）" if u_info else base


def _party_names(rows):
    out = []
    for r in rows or []:
        if isinstance(r, dict):
            out.append(str(r.get("supplier") or r.get("name") or "").strip())
        else:
            out.append(str(r or "").strip())
    return [x for x in out if x]


def _perm_row_filter(rows, perm_ctx, kind):
    """行级权限过滤（不依赖 core.perms，保持本模块零 core 依赖）。

    kind="depot" 按 allowed_depots 过滤仓库行；kind="customer" 按 allowed_customers 过滤客户行。
    受限账号缺 id 或不在白名单内的行一律 fail-closed 丢弃。
    """
    if perm_ctx is None or not rows:
        return list(rows or [])
    try:
        is_admin = bool(getattr(perm_ctx, "is_admin", False)) or \
            str(getattr(perm_ctx, "role", "") or "") == "admin"
    except Exception:
        is_admin = True
    if is_admin:
        return list(rows)
    if kind == "depot":
        flag = bool(getattr(perm_ctx, "depot_flag", False))
        allowed = getattr(perm_ctx, "allowed_depots", None)
        id_keys = ("id", "depotId", "depot_id")
    elif kind == "customer":
        flag = bool(getattr(perm_ctx, "customer_flag", False))
        allowed = getattr(perm_ctx, "allowed_customers", None)
        id_keys = ("id", "organId", "organ_id", "supplierId", "customerId")
    else:
        return list(rows)
    if not flag or allowed is None:
        return list(rows)
    try:
        allowed_set = {int(x) for x in allowed}
    except Exception:
        allowed_set = set()
    out = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        rid = None
        for k in id_keys:
            if r.get(k) not in (None, ""):
                rid = r.get(k)
                break
        try:
            rid = int(rid)
        except (TypeError, ValueError):
            continue  # 受限账号无法证明归属 → fail-closed 不注入
        if rid in allowed_set:
            out.append(r)
    return out


def _depot_name_allowed(depot_rows, name, perm_ctx=None):
    """默认仓名称是否在受限账号白名单内（非受限/无匹配返回语义见下）。"""
    if perm_ctx is None:
        return True
    try:
        is_admin = bool(getattr(perm_ctx, "is_admin", False)) or \
            str(getattr(perm_ctx, "role", "") or "") == "admin"
    except Exception:
        is_admin = True
    if is_admin:
        return True
    if not bool(getattr(perm_ctx, "depot_flag", False)):
        return True
    allowed = getattr(perm_ctx, "allowed_depots", None)
    if allowed is None:
        return True
    try:
        allowed_set = {int(x) for x in allowed}
    except Exception:
        allowed_set = set()
    for r in depot_rows or []:
        if isinstance(r, dict) and str(r.get("name") or "") == str(name or ""):
            try:
                return int(r.get("id")) in allowed_set
            except (TypeError, ValueError):
                return False
    return False


def _master_pool(erp, perm_ctx=None):
    """读取主数据候选池（只读、防御式；任何一路失败都不影响其它，按行级权限过滤）。"""
    pool = {"商品": [], "供应商": [], "客户": [], "仓库": [], "结算账户": []}
    if erp is None:
        return pool
    unit_groups_by_id = {}
    if hasattr(erp, "units"):
        for u in (_safe_call(erp.units, []) or []):
            if isinstance(u, dict) and u.get("id") not in (None, ""):
                unit_groups_by_id[str(u.get("id"))] = u
    pool["商品"] = [_mat_label(m, unit_groups_by_id=unit_groups_by_id)
                  for m in (_safe_call(erp.materials, []) or [])]
    pool["供应商"] = _party_names(_perm_row_filter(
        _safe_call(lambda: erp.suppliers("供应商"), []), perm_ctx, "supplier"))
    pool["客户"] = _party_names(_perm_row_filter(
        _safe_call(lambda: erp.suppliers("客户"), []), perm_ctx, "customer"))
    pool["仓库"] = _party_names(_perm_row_filter(
        _safe_call(erp.depots, []), perm_ctx, "depot"))
    pool["结算账户"] = _party_names(_safe_call(erp.accounts, []))
    return {k: [x for x in v if x] for k, v in pool.items()}


def _master_section(query, pool, top_k=DEFAULT_TOP_K, max_chars=DEFAULT_MAX_MASTER_CHARS):
    """只注入本问句命中的主数据；总长硬封顶 ~300 字。"""
    lines = []
    for label in ("商品", "供应商", "客户", "仓库", "结算账户"):
        hits = _rank_names(pool.get(label) or [], query, top_k=top_k)
        if hits:
            lines.append("%s：%s" % (label, "、".join(hits)))
    if not lines:
        return ("# 相关主数据参考\n"
                "（本问句未命中任何主数据；需要档案时请调用 erp_master / erp_inventory 等工具查询）")
    out = "# 相关主数据参考（名称请直接用这里的写法，商品带型号的整串照抄）\n" + "\n".join(lines)
    if len(out) > max_chars:
        out = out[:max_chars].rstrip("、，,；; ") + "…"
    return out


def _strip_tokens(text):
    """兜底剥离任何令牌字面量（R14 双保险）。"""
    return _TOKEN_VALUE_RE.sub('"confirm_token": ""', str(text or ""))


_BILL_NO_RE = re.compile(r"\b\d{8,14}\b|[A-Z]{2,6}\d{6,}")


def extract_recent_bill_nos(history=None, recent_text="", max_turns=3, limit=8):
    """从最近 max_turns 轮对话文本（或 recent_text）中提取单据编号，去重保序。"""
    chunks = []
    if history:
        for m in list(history)[-(max_turns * 2):]:
            if isinstance(m, dict) and m.get("content"):
                chunks.append(str(m.get("content")))
    if recent_text:
        chunks.append(str(recent_text))
    seen = []
    for chunk in chunks:
        for no in _BILL_NO_RE.findall(chunk):
            if no not in seen:
                seen.append(no)
                if len(seen) >= limit:
                    return seen
    return seen


_SLOT_BIZ_LABELS = {
    "purchase_in": "新建采购入库",
    "purchase_order": "新建采购订单",
    "purchase_return": "新建采购退货",
    "purchase_apply": "新建请购单",
    "sale_out": "新建销售出库",
    "sale_order": "新建销售订单",
    "sale_return": "新建销售退货",
    "retail_out": "新建零售出库",
    "retail_return": "新建零售退货",
    "other_in": "新建其他入库",
    "other_out": "新建其他出库",
    "transfer": "新建调拨单",
    "assemble": "新建组装单",
    "stocktake": "新建盘点单",
}


def summarize_active_actions(active_actions):
    """活跃 ActionSlot 摘要：突出 [slot_index=K] 前缀并含完整可修订草稿上下文，**绝不携带令牌**。"""
    rows = []
    for idx, slot in enumerate(active_actions or []):
        if hasattr(slot, "to_dict"):
            slot = slot.to_dict()
        if not isinstance(slot, dict):
            continue
        draft = slot.get("action_draft") if isinstance(slot.get("action_draft"), dict) else {}
        clar = slot.get("clarification") if isinstance(slot.get("clarification"), dict) else {}
        payload = draft.get("payload") if isinstance(draft.get("payload"), dict) else {}
        kind = str(slot.get("kind") or draft.get("kind") or "").strip()
        domain = str(slot.get("domain") or draft.get("domain") or "").strip()
        status = str(slot.get("status") or ("clarifying" if clar else "draft")).strip()
        title = str(draft.get("title") or draft.get("summary") or clar.get("question") or "").strip()
        slot_no = slot.get("slot_index")
        slot_no = int(slot_no) if isinstance(slot_no, int) and not isinstance(slot_no, bool) else idx
        biz = str(payload.get("biz") or payload.get("sub_type") or "").strip()
        biz_lbl = _SLOT_BIZ_LABELS.get(biz, "")
        seg = "[slot_index=%d] 槽位#%d %s" % (slot_no, slot_no, kind or "（未定类型）")
        if biz_lbl:
            seg += " %s" % biz_lbl
        if domain:
            seg += "（%s）" % domain
        seg += " · %s" % status
        if title and title != biz_lbl:
            seg += " · " + _strip_tokens(title)[:60]
        facts = []
        party = str(payload.get("party") or payload.get("supplier") or payload.get("customer") or "").strip()
        if party:
            facts.append(party[:30])
        depot = str(payload.get("depot") or payload.get("depot_name") or "").strip()
        to_depot = str(payload.get("to_depot") or "").strip()
        if depot and to_depot:
            facts.append("仓库:%s->%s" % (_strip_tokens(depot)[:20], _strip_tokens(to_depot)[:20]))
        elif depot:
            facts.append("仓库:%s" % _strip_tokens(depot)[:24])
        bill_no = str(payload.get("bill_no") or payload.get("number") or (draft.get("target") or {}).get("bill_no") or "").strip()
        if bill_no:
            facts.append("单号:%s" % _strip_tokens(bill_no)[:32])
        oper_time = str(payload.get("oper_time") or payload.get("bill_time") or "").strip()
        if oper_time:
            facts.append("日期:%s" % oper_time[:10])
        items = payload.get("items")
        if isinstance(items, list) and items:
            it_parts = []
            for it in items[:8]:
                if not isinstance(it, dict):
                    continue
                nm = str(it.get("name") or it.get("material") or "").strip()
                qt = it.get("qty") if it.get("qty") is not None else it.get("oper_number")
                unit = str(it.get("unit") or "").strip()
                price = it.get("price") if it.get("price") is not None else it.get("unit_price")
                desc = _strip_tokens(nm)[:24] if nm else ""
                if qt not in (None, ""):
                    q_txt = "x%s%s" % (qt, unit)
                    desc = ("%s %s" % (desc, q_txt)).strip() if desc else q_txt
                if price not in (None, ""):
                    desc = ("%s @%s" % (desc, price)).strip() if desc else "@%s" % price
                if desc:
                    it_parts.append(desc)
            if it_parts:
                suffix = "等%d项" % len(items) if len(items) > 8 else ""
                facts.append("、".join(it_parts) + suffix)
        total = payload.get("total")
        if total in (None, ""):
            total = payload.get("total_price")
        if total in (None, ""):
            total = payload.get("amount")
        if total not in (None, ""):
            facts.append("合计%s元" % total)
        pay_amt = payload.get("pay_amount")
        if pay_amt not in (None, ""):
            facts.append("实付/收%s元" % pay_amt)
        if facts:
            seg += " · " + " · ".join(_strip_tokens(x) for x in facts)
        rows.append(seg)
    return rows


def _history_rows(history, turns=DEFAULT_HISTORY_TURNS, max_chars=DEFAULT_HISTORY_CHARS):
    rows = []
    for m in (history or [])[-turns:]:
        if not isinstance(m, dict):
            continue
        role = "用户" if m.get("role") == "user" else "助手"
        content = _strip_tokens(str(m.get("content") or "").strip())[:max_chars]
        if content:
            rows.append("%s：%s" % (role, content))
    return rows


def history_from_legacy_context(context_block):
    """兼容桥：调用方（ask.py / agents/*，WP-4 独占）尚未透传 history 时，
    从旧 context_block 里把「# 当前会话」分段还原成 [{role, content}]，避免精简后丢会话记忆。
    """
    text = str(context_block or "")
    marker = "# 当前会话"
    pos = text.find(marker)
    if pos < 0:
        return []
    seg = text[pos + len(marker):]
    nxt = seg.find("\n# ")
    if nxt >= 0:
        seg = seg[:nxt]
    out = []
    for line in seg.splitlines():
        line = line.strip()
        if not line or line.startswith("（") or line.startswith("("):
            continue
        if line.startswith("用户："):
            out.append({"role": "user", "content": line[len("用户："):].strip()})
        elif line.startswith("助手："):
            out.append({"role": "assistant", "content": line[len("助手："):].strip()})
    return out


def build_compact_context(erp, query, history=None, active_actions=None,
                          top_k=DEFAULT_TOP_K, max_master_chars=DEFAULT_MAX_MASTER_CHARS,
                          history_turns=DEFAULT_HISTORY_TURNS, now=None, perm_ctx=None,
                          recent_text="", bill_history=None):
    """构建 messages[1]（user）用的精简动态上下文。

    硬约束：
    - 默认 **0 字节 SQL DDL**（本模块永不 import dbread）；
    - 主数据只注入 2-gram 预筛命中的 Top-K，总长封顶 `max_master_chars`（默认 900 字）；
    - 活跃 ActionSlot 摘要**不含令牌**；
    - 任何 ERP 异常都降级为「日期 + 默认设置」的最小上下文，绝不抛错。
    """
    q = str(query or "")
    match_parts = [q]
    if recent_text:
        match_parts.append(str(recent_text)[:600])
    elif history:
        for m in (history or [])[-4:]:
            if isinstance(m, dict) and m.get("content"):
                match_parts.append(str(m.get("content"))[:200])
    match_q = " ".join(p for p in match_parts if p)

    t = now if now is not None else time.localtime()
    today = time.strftime("%Y-%m-%d", t)
    month = time.strftime("%Y-%m", t)
    parts = ["# 当前日期与默认设置\n今天：%s，本月：%s" % (today, month)]

    if erp is not None:
        dep_in = _safe_call(lambda: erp.default_depot_name("in"), "")
        dep_out = _safe_call(lambda: erp.default_depot_name("out"), "")
        # 受限账号不得在上下文里看到未授权仓库名（fail-closed）
        dep_rows = _safe_call(erp.depots, []) or []
        if dep_in and not _depot_name_allowed(dep_rows, dep_in, perm_ctx):
            dep_in = ""
        if dep_out and not _depot_name_allowed(dep_rows, dep_out, perm_ctx):
            dep_out = ""
        if dep_in or dep_out:
            parts[0] += "\n默认入库仓：%s；默认出库仓：%s" % (dep_in or "（未配置）", dep_out or "（未配置）")

    parts.append(_master_section(match_q, _master_pool(erp, perm_ctx=perm_ctx),
                                 top_k=top_k, max_chars=max_master_chars))

    conv = _history_rows(history, turns=history_turns)
    slots = summarize_active_actions(active_actions)
    bill_nos = extract_recent_bill_nos(bill_history if bill_history is not None else history, recent_text=recent_text)
    if conv or slots or bill_nos:
        seg = ["# 当前会话与活跃草稿（供代词、追问和草稿修正使用）"]
        seg.extend(conv)
        if bill_nos:
            seg.append("最近提及单号：" + "、".join(bill_nos))
        if slots:
            seg.append("未提交草稿槽位（修订时按槽位号指代）：")
            seg.extend("- " + s for s in slots)
        parts.append("\n".join(seg))

    return "\n\n".join(p for p in parts if p)


def contains_sql_ddl(text):
    """自检用：上下文里是否混入了建表 DDL（R12 硬约束）。"""
    s = str(text or "")
    return bool(re.search(r"CREATE\s+TABLE|ENGINE\s*=\s*InnoDB|DEFAULT\s+CHARSET", s, re.I))
