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
DEFAULT_MAX_MASTER_CHARS = 300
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


def _mat_label(m):
    """商品写法：名字 + 型号整串（同名不同规格靠型号区分）。"""
    if not isinstance(m, dict):
        return str(m or "").strip()
    name = str(m.get("name") or "").strip()
    model = str(m.get("model") or "").strip()
    return f"{name} {model}" if name and model else name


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
    pool["商品"] = [_mat_label(m) for m in (_safe_call(erp.materials, []) or [])]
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


def summarize_active_actions(active_actions):
    """活跃 ActionSlot 摘要：只取槽位号/类型/域/状态/标题，**绝不携带令牌**。"""
    rows = []
    for idx, slot in enumerate(active_actions or [], 1):
        if hasattr(slot, "to_dict"):
            slot = slot.to_dict()
        if not isinstance(slot, dict):
            continue
        draft = slot.get("action_draft") if isinstance(slot.get("action_draft"), dict) else {}
        clar = slot.get("clarification") if isinstance(slot.get("clarification"), dict) else {}
        kind = str(slot.get("kind") or draft.get("kind") or "").strip()
        domain = str(slot.get("domain") or draft.get("domain") or "").strip()
        status = str(slot.get("status") or ("clarifying" if clar else "draft")).strip()
        title = str(draft.get("title") or draft.get("summary") or clar.get("question") or "").strip()
        slot_no = slot.get("slot_index")
        slot_no = int(slot_no) if isinstance(slot_no, int) else idx
        seg = "槽位#%d %s" % (slot_no, kind or "（未定类型）")
        if domain:
            seg += "（%s）" % domain
        seg += " · %s" % status
        if title:
            seg += " · " + _strip_tokens(title)[:80]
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
                          history_turns=DEFAULT_HISTORY_TURNS, now=None, perm_ctx=None):
    """构建 messages[1]（user）用的精简动态上下文。

    硬约束：
    - 默认 **0 字节 SQL DDL**（本模块永不 import dbread）；
    - 主数据只注入 2-gram 预筛命中的 Top-K，总长 ~300 字；
    - 活跃 ActionSlot 摘要**不含令牌**；
    - 任何 ERP 异常都降级为「日期 + 默认设置」的最小上下文，绝不抛错。
    """
    q = str(query or "")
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

    parts.append(_master_section(q, _master_pool(erp, perm_ctx=perm_ctx),
                                 top_k=top_k, max_chars=max_master_chars))

    conv = _history_rows(history, turns=history_turns)
    slots = summarize_active_actions(active_actions)
    if conv or slots:
        seg = ["# 当前会话与活跃草稿（供代词、追问和草稿修正使用）"]
        seg.extend(conv)
        if slots:
            seg.append("未提交草稿槽位（修订时按槽位号指代）：")
            seg.extend("- " + s for s in slots)
        parts.append("\n".join(seg))

    return "\n\n".join(p for p in parts if p)


def contains_sql_ddl(text):
    """自检用：上下文里是否混入了建表 DDL（R12 硬约束）。"""
    s = str(text or "")
    return bool(re.search(r"CREATE\s+TABLE|ENGINE\s*=\s*InnoDB|DEFAULT\s+CHARSET", s, re.I))
