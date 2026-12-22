#!/usr/bin/env python3
"""ActionDraft 统一数据结构、Diff 计算与快照哈希（ADR-20 / v2）。

K0 契约冻结后，14 类 kind、风险等级与澄清协议常量统一从 `core.contracts` 导入
（本模块继续按原名再导出，保证 v5 消费者零改动）。
"""
import math
import uuid
from datetime import datetime, timedelta

from .. import gate as gatemod
from ..contracts import (  # noqa: F401  （按原名再导出，向后兼容）
    ACTION_KINDS,
    CLARIFICATION_STATUS,
    FORBIDDEN_RISK,
    RISK_LEVELS,
    ZERO_TRUST_DROPPED_KEYS,
    ActionDraftV2,
    ClarificationRequest,
    is_clarification,
)

REVERSE_HINTS = {
    "bill.create": "未审核：可作废删除；已审核：先反审核，或用红冲单冲销",
    "finance.create": "未审核：可删除；已审核：先反审核再删除",
    "master.create": "可以停用（toggle），不支持物理删除",
    "bill.update": "再改一次，把 diff 里的 before 值改回去",
    "finance.update": "再改一次，把 diff 里的 before 值改回去",
    "master.update": "再改一次，把 diff 里的 before 值改回去",
    "master.toggle": "再执行一次反向启停",
    "bill.audit": "执行对应的 bill.unaudit",
    "finance.audit": "执行对应的 finance.unaudit",
    "bill.unaudit": "执行对应的 bill.audit",
    "finance.unaudit": "执行对应的 finance.audit",
    "order.close": "jshERP 不支持撤销强制结案，请谨慎操作",
    "bill.void": "jshERP 为逻辑删除（delete_flag='1'）且无 REST 恢复接口：作废后需要由管理员在 jshERP 数据层面恢复",
    "finance.void": "jshERP 为逻辑删除（delete_flag='1'）且无 REST 恢复接口：作废后需要由管理员在 jshERP 数据层面恢复",
}

BATCH_KINDS = {
    "bill.audit", "bill.unaudit",
    "finance.audit", "finance.unaudit",
    "order.close",
    "bill.void", "finance.void",
}
BATCH_MAX_LIMIT = 50


def normalize_id_list(val):
    """把 int / 逗号串 / list 统一规整为去空字符串列表。"""
    if val is None or val == "":
        return []
    if isinstance(val, (list, tuple, set)):
        out = []
        for x in val:
            out.extend(normalize_id_list(x))
        return out
    s = str(val).strip()
    if not s:
        return []
    return [p.strip() for p in s.split(",") if p.strip()]


def target_count(action):
    """规整 payload.id / payload.ids / payload.numbers，返回批量操作影响的记录数。"""
    if not isinstance(action, dict):
        return 0
    kind = str(action.get("kind") or "")
    if kind not in BATCH_KINDS:
        return 1
    p = action.get("payload") or {}
    t = action.get("target") or {}
    for src in (p.get("ids"), p.get("id"), p.get("numbers"), p.get("number"), t.get("ids"), t.get("numbers")):
        items = normalize_id_list(src)
        if items:
            return len(items)
    return 1


def apply_batch_escalation(action, threshold=5):
    """批量操作超阈值自动升级为 L3；超过硬上限 50 条直接报错。"""
    if not isinstance(action, dict):
        return action
    kind = str(action.get("kind") or "")
    if kind not in BATCH_KINDS:
        return action
    n = target_count(action)
    if n > BATCH_MAX_LIMIT:
        action.setdefault("errors", []).append(f"单次最多批量处理 {BATCH_MAX_LIMIT} 条")
    if n > int(threshold) and action.get("risk") in ("L1", "L2"):
        action["risk"] = "L3"
        action["confirm_code"] = f"批量{n}条"
        action.setdefault("warnings", []).append(f"一次影响 {n} 条记录，已按 L3 高危处理")
    elif n > int(threshold) and action.get("risk") == "L3" and not str(action.get("confirm_code") or "").strip():
        action["confirm_code"] = f"批量{n}条"
    return action


def snapshot_hash(before):
    if not before:
        return ""
    return gatemod.digest_of(before)


def bill_before_snapshot(head):
    """单据/财务单统一乐观锁快照（resolve 与 fetch_live_before 共用，保证哈希稳定）。"""
    if not isinstance(head, dict):
        return None
    return {
        "id": head.get("id"),
        "number": head.get("number") or head.get("billNo") or "",
        "status": str(head.get("status") or ""),
        "totalPrice": head.get("totalPrice"),
        "remark": head.get("remark") or "",
    }


def master_before_snapshot(row):
    """主数据统一乐观锁快照（resolve 与 fetch_live_before 共用，保证哈希稳定）。"""
    if not isinstance(row, dict) or not row:
        return None
    snap = dict(row)
    snap.pop("tenantId", None)
    return snap


def compute_diff(before, after, fields=None):
    """生成字段级变更表 [{field, before, after}]。"""
    b = before if isinstance(before, dict) else {}
    a = after if isinstance(after, dict) else {}
    keys = list(fields) if fields else sorted(set(b.keys()) | set(a.keys()))
    out = []
    for k in keys:
        bv, av = b.get(k), a.get(k)
        if bv != av:
            out.append({"field": str(k), "before": bv, "after": av})
    return out


def _normalize_oper_time(raw):
    """规范化业务日期时间为 'YYYY-MM-DD HH:MM:SS'。

    - 空值/None：当前时间；
    - '今天'/'昨天'/'前天'：换算为对应日期（今天保留当前时分秒，过去日期取 12:00:00）；
    - 'YYYY-MM-DD'（合法 10 位日期）：今天保留当前时分秒，否则补 ' 12:00:00'；
    - 'YYYY-MM-DD HH:MM'：补 ':00'；
    - 'YYYY-MM-DD HH:MM:SS'：原样返回（支持 'T' 分隔）；
    - 其它无法识别的字符串：去除首尾空白后原样返回。
    """
    now = datetime.now()
    now_hms = now.strftime("%H:%M:%S")
    today_s = now.strftime("%Y-%m-%d")
    if raw is None:
        return now.strftime("%Y-%m-%d %H:%M:%S")
    s = str(raw).strip()
    if not s:
        return now.strftime("%Y-%m-%d %H:%M:%S")
    rel_map = {"今天": 0, "今日": 0, "昨天": -1, "昨日": -1, "前天": -2}
    if s in rel_map:
        d = (now.date() + timedelta(days=rel_map[s])).strftime("%Y-%m-%d")
        return f"{d} {now_hms}" if d == today_s else f"{d} 12:00:00"
    s_norm = s.replace("T", " ").replace("/", "-")
    if len(s_norm) == 10 and s_norm[4] == "-" and s_norm[7] == "-":
        try:
            dt = datetime.strptime(s_norm, "%Y-%m-%d")
            d = dt.strftime("%Y-%m-%d")
            return f"{d} {now_hms}" if d == today_s else f"{d} 12:00:00"
        except ValueError:
            return s
    if len(s_norm) == 16 and s_norm[10] == " " and s_norm[13] == ":":
        try:
            dt = datetime.strptime(s_norm, "%Y-%m-%d %H:%M")
            return dt.strftime("%Y-%m-%d %H:%M:00")
        except ValueError:
            return s
    if len(s_norm) == 19 and s_norm[10] == " " and s_norm[13] == ":" and s_norm[16] == ":":
        try:
            dt = datetime.strptime(s_norm, "%Y-%m-%d %H:%M:%S")
            return dt.strftime("%Y-%m-%d %H:%M:%S")
        except ValueError:
            return s
    return s


def attach_replace_slot(act, payload):
    """把可选 payload.replace_slot（非 bool 非负整数）透传到 act['meta']['replace_slot']。"""
    if not isinstance(act, dict) or not isinstance(payload, dict):
        return act
    rs = payload.get("replace_slot")
    if rs is None or isinstance(rs, bool) or rs == "":
        return act
    slot_idx = None
    if isinstance(rs, int):
        slot_idx = rs
    elif isinstance(rs, float):
        if math.isfinite(rs) and rs.is_integer():
            slot_idx = int(rs)
    elif isinstance(rs, str):
        s = rs.strip()
        if s.isdigit():
            slot_idx = int(s)
    if slot_idx is not None and slot_idx >= 0:
        meta = act.get("meta")
        if not isinstance(meta, dict):
            meta = {}
            act["meta"] = meta
        meta["replace_slot"] = slot_idx
    return act


def _num(v, default=0.0):
    try:
        return default if v in (None, "") else float(v)
    except (TypeError, ValueError):
        return default


def semantic_key(action):
    """K5 语义指纹（spec/tool-and-action-contract.md §5.1）。

    保留业务本质差异维度：`bill.create` 含 `oper_time[:10]` 与 `round(price, 2)`，
    `finance.create` 含 `bill_time[:10]`；仅忽略易被模型微调的 remark 与 id。
    """
    a = action if isinstance(action, dict) else {}
    kind = str(a.get("kind") or "")
    p = a.get("payload") or {}
    t = a.get("target") or {}
    if kind == "bill.create":
        sig = sorted(
            (str(it.get("material_id") or it.get("name") or ""),
             round(_num(it.get("qty")), 3),
             str(it.get("unit") or ""),
             round(_num(it.get("price")), 2))
            for it in (p.get("items") or []) if isinstance(it, dict)
        )
        return ("bill.create:{biz}:{organ}:{depot}:{day}:{sig}").format(
            biz=p.get("biz") or "",
            organ=t.get("organ_id") or p.get("party") or "",
            depot=t.get("depot_id") or p.get("depot") or "",
            day=str(p.get("oper_time") or "")[:10],
            sig=sig,
        )
    if kind == "finance.create":
        rows = [r for r in (p.get("rows") or []) if isinstance(r, dict)]
        total = round(sum(abs(_num(r.get("eachAmount"))) for r in rows), 2)
        return ("finance.create:{ftype}:{organ}:{day}:{total}:{bills}").format(
            ftype=p.get("ftype") or "",
            organ=t.get("organ_id") or p.get("organ_id") or p.get("party") or "",
            day=str(p.get("bill_time") or "")[:10],
            total=total,
            bills=sorted(str(r.get("billNumber") or "") for r in rows),
        )
    if kind == "master.create":
        fields = p.get("fields") or {}
        name = fields.get("supplier") or fields.get("name") or ""
        return f"master.create:{p.get('entity') or ''}:{name}"
    target_type = t.get("target_type") or t.get("entity") or ""
    ident = t.get("id") or t.get("number") or t.get("ids") or t.get("numbers") or ""
    return f"{kind}:{target_type}:{ident}"


def make_action_draft(kind, domain, risk, title, payload, target=None,
                      before=None, diff=None, reason="", summary="",
                      warnings=None, errors=None, confirm_code="", reverse_hint="",
                      editable_fields=None, field_provenance=None, suggestions=None,
                      dedupe_hits=None):
    if kind not in ACTION_KINDS:
        raise ValueError(f"未知 ActionDraft kind：{kind}")
    r = str(risk or "L1").upper()
    if r == "L4" or r not in RISK_LEVELS:
        raise ValueError(f"非法或禁止的风险等级：{r}")
    hint = str(reverse_hint or REVERSE_HINTS.get(kind) or "")
    draft = {
        "id": uuid.uuid4().hex[:12],
        "kind": kind,
        "domain": str(domain or "core"),
        "risk": r,
        "title": str(title or kind),
        "target": dict(target or {}),
        "payload": dict(payload or {}),
        "before": dict(before) if isinstance(before, dict) else None,
        "diff": list(diff or []),
        "reason": str(reason or ""),
        "summary": str(summary or title or kind),
        "warnings": list(warnings or []),
        "errors": list(errors or []),
        "confirm_code": str(confirm_code or ""),
        "reverse_hint": hint,
        # —— ActionDraft v2 增量字段（ADR-20；v5 消费者零改动）——
        "editable_fields": list(editable_fields or []),
        "field_provenance": dict(field_provenance or {}),
        "suggestions": list(suggestions or []),
        "dedupe_hits": list(dedupe_hits or []),
    }
    draft["semantic_key"] = semantic_key(draft)
    return draft


def validate_action_draft(action):
    errs = []
    if not isinstance(action, dict):
        return ["ActionDraft 必须是对象"]
    if action.get("kind") not in ACTION_KINDS:
        errs.append(f"未知操作类型：{action.get('kind')}")
    r = str(action.get("risk") or "").upper()
    if r == "L4" or r not in RISK_LEVELS:
        errs.append(f"非法风险等级：{r}")
    if r in ("L2", "L3") and not str(action.get("reason") or "").strip():
        errs.append("L2/L3 变更或高危操作必须填写原因（reason）")
    if r in ("L2", "L3") and (not isinstance(action.get("before"), dict) or not action.get("before")):
        errs.append("L2/L3 操作缺少 before 快照")
    if r == "L3" and not str(action.get("confirm_code") or "").strip():
        errs.append("L3 高危操作缺少二次确认码（confirm_code）")
    errs.extend(str(e) for e in (action.get("errors") or []) if e)
    return errs


# --------------------------------------------------------------------------
# K3 · Clarification Gate（ADR-16 贯通 / R15 严禁静默编造交易要素）
# --------------------------------------------------------------------------
# 14 类操作的 HARD_REQUIRED 权威表（spec/tool-and-action-contract.md §2.3）。
# 缺失任一项必须返回 ClarificationRequest（confirm_token=""），严禁编造默认值出草稿。
HARD_REQUIRED = {
    "bill.create": {
        "_default": ("items[].name", "items[].qty>0"),
        "purchase_apply": ("items[].name", "items[].qty>0"),
        "purchase_order": ("party", "items[].name", "items[].qty>0"),
        "purchase_in": ("party", "items[].name", "items[].qty>0"),
        "purchase_return": ("party", "items[].name", "items[].qty>0"),
        "sale_order": ("party", "items[].name", "items[].qty>0"),
        "sale_out": ("party", "items[].name", "items[].qty>0"),
        "sale_return": ("party", "items[].name", "items[].qty>0"),
        "retail_out": ("items[].name", "items[].qty>0"),
        "retail_back": ("items[].name", "items[].qty>0"),
        "other_in": ("items[].name", "items[].qty>0"),
        "other_out": ("items[].name", "items[].qty>0"),
        "allocation_out": ("depot", "to_depot", "items[].name", "items[].qty>0"),
        "assemble": ("items[].name", "items[].qty>0"),
        "disassemble": ("items[].name", "items[].qty>0"),
        "stocktake": ("depot", "items[].name", "items[].actual_qty>=0"),
    },
    "finance.create": {
        "money_in": ("party", "amount>0"),
        "money_out": ("party", "amount>0"),
        "item_in": ("amount>0", "in_out_item"),
        "item_out": ("amount>0", "in_out_item"),
        "giro": ("account", "to_account", "amount>0"),
        "advance_in": ("party", "to_account", "amount>0"),
    },
    "master.create": ("entity", "name"),
    "master.update": ("entity", "id|name", "changes", "reason"),
    "master.toggle": ("entity", "id|name", "enabled", "reason"),
    "bill.update": ("number", "changes|items|header_ops|item_ops", "reason"),
    "finance.update": ("number", "changes|rows|header_ops|item_ops", "reason"),
    "bill.audit": ("number|numbers", "reason"),
    "bill.unaudit": ("number|numbers", "reason"),
    "finance.audit": ("number|numbers", "reason"),
    "finance.unaudit": ("number|numbers", "reason"),
    "order.close": ("number|numbers", "reason"),
    "bill.void": ("number|numbers", "reason"),
    "finance.void": ("number|numbers", "reason"),
}

_FIELD_LABELS = {
    "party": "往来单位",
    "depot": "仓库",
    "to_depot": "调入仓库",
    "items": "商品明细",
    "items[].name": "商品名称",
    "items[].qty": "数量",
    "items[].actual_qty": "实盘数量",
    "amount": "金额",
    "account": "转出账户",
    "to_account": "转入/收款账户",
    "in_out_item": "收支项目",
    "entity": "主数据类型",
    "name": "名称",
    "id|name": "档案 ID 或名称",
    "changes": "变更字段",
    "reason": "变更原因",
    "number": "单据编号",
    "number|numbers": "单据编号",
    "enabled": "启用/停用",
}

_FIELD_REASONS = {
    "party": "交易对手必须由用户指定，严禁 AI 替用户挑供应商/客户",
    "items[].qty": "交易数量必须大于 0（模糊量词一律追问，不猜 1）",
    "items[].name": "必须指明商品名称",
    "items[].actual_qty": "盘点必须提供实盘数量（≥ 0）",
    "amount": "金额必须大于 0（严禁不问自填金额）",
    "reason": "L2/L3 变更与高危操作必须留下审计原因",
    "number|numbers": "必须提供可唯一定位的单据编号",
    "id|name": "必须提供档案 id 或能唯一定位的名称",
}


def _to_num(v, default=0.0):
    try:
        return default if v in (None, "") else float(v)
    except (TypeError, ValueError):
        return default


def _missing(field, reason=None, label=None):
    return {
        "field": field,
        "label": label or _FIELD_LABELS.get(field, field),
        "reason": reason or _FIELD_REASONS.get(field, f"缺少必填要素：{field}"),
        "required": True,
    }


def _items_missing(items, biz):
    out = []
    if not isinstance(items, (list, tuple)) or not items:
        return [_missing("items", "至少需要一项商品明细")]
    for i, it in enumerate(items):
        it = it if isinstance(it, dict) else {}
        if not str(it.get("name") or "").strip():
            out.append(_missing(f"items[{i}].name", "必须指明商品名称"))
        if biz == "stocktake":
            # 与 resolve_bill_create 同口径：实盘数量可由 actual_qty 或 qty 提供
            aq = it.get("actual_qty") if it.get("actual_qty") is not None else it.get("qty")
            if aq is None or _to_num(aq, -1.0) < 0:
                out.append(_missing(f"items[{i}].actual_qty", "盘点必须提供实盘数量（≥ 0）"))
        elif _to_num(it.get("qty")) <= 0:
            out.append(_missing(f"items[{i}].qty"))
    return out


def missing_hard_fields(kind, payload):
    """按 HARD_REQUIRED 表检查缺失的关键交易要素，返回缺失项列表（空表示可继续解析）。"""
    p = payload if isinstance(payload, dict) else {}
    k = str(kind or "")
    spec = HARD_REQUIRED.get(k)
    if spec is None:
        return []
    if k == "bill.create":
        biz = str(p.get("biz") or "purchase_in").strip()
        need = spec.get(biz, spec["_default"])
        out = []
        if "party" in need and not str(p.get("party") or "").strip():
            out.append(_missing("party"))
        if "depot" in need and not str(p.get("depot") or "").strip():
            out.append(_missing("depot"))
        if "to_depot" in need and not str(p.get("to_depot") or "").strip():
            out.append(_missing("to_depot"))
        if any(x.startswith("items") for x in need):
            out.extend(_items_missing(p.get("items"), biz))
        return out
    if k == "finance.create":
        from .finance import normalize_ftype
        raw_ftype = p.get("ftype")
        ftype = normalize_ftype(raw_ftype)
        if not ftype or ftype not in spec:
            return [_missing("ftype", f"未知财务单类型：{raw_ftype}")]
        need = spec[ftype]
        rows = p.get("rows") if isinstance(p.get("rows"), (list, tuple)) else []
        total = sum(abs(_to_num(r.get("eachAmount") or r.get("amount"))) for r in rows if isinstance(r, dict))
        amount = _to_num(p.get("amount")) + total
        out = []
        if "party" in need and not str(p.get("party") or "").strip():
            out.append(_missing("party"))
        if "amount>0" in need and amount <= 0:
            out.append(_missing("amount"))
        if "account" in need and not (p.get("account_id") or str(p.get("account") or "").strip()):
            out.append(_missing("account"))
        if "to_account" in need:
            has_to = bool(p.get("to_account_id") or str(p.get("to_account") or "").strip()
                          or any((r.get("accountId") or r.get("to_account")) for r in rows if isinstance(r, dict)))
            if not has_to:
                out.append(_missing("to_account"))
        if "in_out_item" in need:
            has_item = bool(p.get("in_out_item_id") or str(p.get("in_out_item") or "").strip()
                            or any(r.get("inOutItemId") for r in rows if isinstance(r, dict)))
            if not has_item:
                out.append(_missing("in_out_item"))
        return out
    if k == "master.create":
        fields = p.get("fields") if isinstance(p.get("fields"), dict) else {}
        out = []
        if not str(p.get("entity") or "").strip():
            out.append(_missing("entity"))
        nm = str(fields.get("name") or fields.get("supplier") or fields.get("单位名称") or "").strip()
        if not nm:
            out.append(_missing("name"))
        return out
    if k in ("master.update", "master.toggle"):
        out = []
        if not str(p.get("entity") or "").strip():
            out.append(_missing("entity"))
        if p.get("id") in (None, "") and not str(p.get("name") or p.get("target_name") or "").strip():
            out.append(_missing("id|name"))
        if k == "master.update":
            changes = p.get("changes")
            if not (isinstance(changes, dict) and changes):
                out.append(_missing("changes"))
        else:
            if "enabled" not in p:
                out.append(_missing("enabled"))
        if not str(p.get("reason") or "").strip():
            out.append(_missing("reason"))
        return out
    if k in ("bill.update", "finance.update"):
        out = []
        if not str(p.get("number") or p.get("bill_no") or "").strip():
            out.append(_missing("number"))
        has_change = bool(
            (isinstance(p.get("changes"), dict) and p.get("changes"))
            or p.get("items") or p.get("rows")
            or p.get("header_ops") or p.get("item_ops")
        )
        if not has_change:
            out.append(_missing("changes", "至少需要一项变更字段或行明细"))
        if not str(p.get("reason") or "").strip():
            out.append(_missing("reason"))
        return out
    if k in ("bill.audit", "bill.unaudit", "finance.audit", "finance.unaudit",
             "order.close", "bill.void", "finance.void"):
        out = []
        nums = p.get("numbers") if p.get("numbers") is not None else p.get("number")
        if not normalize_id_list(nums):
            out.append(_missing("number|numbers"))
        if not str(p.get("reason") or "").strip():
            out.append(_missing("reason"))
        return out
    return []


def make_clarification(kind, domain, missing, question="", candidates=None,
                       suggestions=None, partial_payload=None, title=""):
    """构造 ClarificationRequest dict（status=needs_clarification，confirm_token=""）。"""
    labels = "、".join(dict.fromkeys(str(m.get("label") or m.get("field")) for m in (missing or [])))
    q = question or f"执行 {kind} 还缺少：{labels}。无法替你编造交易要素；请补充后再试（写入必须先生成草稿并经人工确认）。"
    clar = ClarificationRequest(
        kind=str(kind or ""), domain=str(domain or "core"),
        title=title or "需要补充关键信息",
        question=q,
        missing_fields=list(missing or []),
        candidates=list(candidates or []),
        suggestions=list(suggestions or []),
        partial_payload=dict(partial_payload or {}),
    )
    return clar.to_dict()


def domain_of_kind(kind):
    k = str(kind or "")
    if k.startswith("bill."):
        return "workflow" if k != "bill.create" else "purchase"
    if k.startswith("finance."):
        return "finance"
    if k.startswith("master."):
        return "master"
    if k == "order.close":
        return "workflow"
    return "core"


def clarify_if_missing(kind, payload):
    """Clarification Gate 统一入口：缺 HARD_REQUIRED 即返回澄清对象，否则 None。"""
    missing = missing_hard_fields(kind, payload)
    if not missing:
        return None
    p = payload if isinstance(payload, dict) else {}
    partial = {k: v for k, v in p.items() if k not in ("items", "rows", "fields")}
    return make_clarification(kind, domain_of_kind(kind), missing, partial_payload=partial)


# --------------------------------------------------------------------------
# K3 · patch_action（零信任补丁：ADR-27 / R16）
# --------------------------------------------------------------------------
def _merge_item_edits(old_items, new_items, id_key="material_id"):
    """行级补丁合并（支持 id / _index 定位、_delete 删行、_new 新增、保留全部未触及行）。

    - 按稳定 id（或 _index / 唯一 id_key）匹配原行，未提及的原行按原顺序保留；
    - `_delete: true` 显式删行；`_new: true` 或未匹配行追加到末尾；
    - 只改数量/单价/备注 → 保留原行 `material_id` 锁定；
    - 改商品名 → 立即清除原 `material_id`，触发重新三级匹配（防张冠李戴）。
    """
    olds = [dict(x) for x in (old_items or []) if isinstance(x, dict)]
    incoming = list(new_items or [])
    if not incoming:
        return olds

    def _clean_flags(d):
        out_d = dict(d)
        out_d.pop("_delete", None)
        out_d.pop("_new", None)
        out_d.pop("_index", None)
        return out_d

    def _apply_merge(old, new):
        row = dict(old)
        clean_new = _clean_flags(new)
        row.update(clean_new)
        new_name = str(row.get("name") or "").strip()
        old_name = str(old.get("name") or "").strip()
        if new_name and old_name and new_name != old_name:
            row.pop(id_key, None)          # 改名 → 解锁，触发重新三级匹配
        return row

    old_by_id = {
        str(o.get("id")): i for i, o in enumerate(olds) if o.get("id") not in (None, "")
    }
    has_targeted = any(
        isinstance(n, dict) and (
            n.get("_delete") or n.get("_new") or n.get("_index") is not None
            or (n.get("id") not in (None, "") and str(n.get("id")) in old_by_id)
        )
        for n in incoming
    )
    if not has_targeted:
        # 无显式定位键：按位置合并并保留未被提及的后续原行
        res = list(olds)
        for i, new in enumerate(incoming):
            if not isinstance(new, dict):
                if i < len(res):
                    res[i] = new
                else:
                    res.append(new)
                continue
            if i < len(res):
                res[i] = _apply_merge(res[i], new)
            else:
                res.append(_clean_flags(new))
        return res

    res = [dict(o) for o in olds]
    deleted = set()
    appended = []
    for i, new in enumerate(incoming):
        if not isinstance(new, dict):
            appended.append(new)
            continue
        is_del = bool(new.get("_delete"))
        is_new = bool(new.get("_new"))
        if is_new:
            if not is_del:
                appended.append(_clean_flags(new))
            continue
        tidx = None
        if new.get("id") not in (None, "") and str(new.get("id")) in old_by_id:
            tidx = old_by_id[str(new.get("id"))]
        elif new.get("_index") is not None:
            try:
                cand_i = int(new.get("_index"))
                if 0 <= cand_i < len(res):
                    tidx = cand_i
            except (TypeError, ValueError):
                tidx = None
        elif new.get(id_key) not in (None, ""):
            kv = str(new.get(id_key))
            matches = [j for j, o in enumerate(res) if str(o.get(id_key) or "") == kv]
            if len(matches) == 1:
                tidx = matches[0]
        if tidx is None:
            if not is_del:
                appended.append(_clean_flags(new))
            continue
        if is_del:
            deleted.add(tidx)
        else:
            res[tidx] = _apply_merge(res[tidx], new)
    return [res[j] for j in range(len(res)) if j not in deleted] + appended


_PATCH_LOCATOR_KEYS = (
    "number", "bill_no", "numbers", "ids", "id", "entity", "name", "target_name",
    "reason", "to_status", "target_type", "order_kind", "unit", "bar_code", "barcode",
    "enabled", "party_type", "type",
)

_UPDATE_KINDS = ("bill.update", "finance.update", "master.update", "master.toggle")
_FLOW_KINDS = ("bill.audit", "bill.unaudit", "finance.audit", "finance.unaudit",
               "order.close", "bill.void", "finance.void")


def patch_action(action_draft, edits, erp=None, omni_cfg=None):
    """零信任补丁：丢弃客户端 before/risk/confirm_code/diff，重解析并现查 live_before。

    - 丢弃 `ZERO_TRUST_DROPPED_KEYS`（客户端伪造的 before/risk/confirm_code/diff 等）；
    - 改商品名 → 解锁 `material_id`（换交易对手 → 解锁 `organ_id`）；仅改数量/单价 → 保留锁定；
    - L2/L3 强制现查 `live_before` 并重算 risk（risk 由服务端 resolve 决定，绝不信任客户端）；
    - 触发澄清时返回 ClarificationRequest（confirm_token=""），绝不产出草稿。

    返回新 ActionDraft v2（附带 `diff_from_prev` 与重算后的 `before_hash`）。
    """
    from .. import actions as _pkg   # 延迟导入，避免 base ↔ 包级循环依赖

    if not isinstance(action_draft, dict) or is_clarification(action_draft):
        raise ValueError("patch_action 需要一个可提交的 ActionDraft")
    kind = str(action_draft.get("kind") or "")
    if kind not in ACTION_KINDS:
        raise ValueError(f"未知 ActionDraft kind：{kind}")
    ed = dict(edits or {})
    for k in ZERO_TRUST_DROPPED_KEYS:      # 零信任：一律丢弃客户端伪造字段
        ed.pop(k, None)

    src_payload = dict(action_draft.get("payload") or {})
    target = dict(action_draft.get("target") or {})

    if kind in _UPDATE_KINDS or kind in _FLOW_KINDS:
        # 变更/流转类：只用定位键 + 本次补丁重解析，绝不复用客户端回传的 diff/before
        payload = {}
        for k in _PATCH_LOCATOR_KEYS:
            if src_payload.get(k) not in (None, ""):
                payload[k] = src_payload[k]
            elif target.get(k) not in (None, ""):
                payload[k] = target[k]
            elif action_draft.get(k) not in (None, ""):
                payload[k] = action_draft[k]
        if kind == "master.update" and "changes" not in ed:
            ed = {"changes": {k: v for k, v in ed.items() if k not in _PATCH_LOCATOR_KEYS}}
        payload.update(ed)
    else:
        payload = dict(src_payload)
        if kind == "master.create":
            # 主数据字段在 payload.fields 下；修订指令（如「不是供应商是客户」）可能给
            # {"fields": {...}} 或顶层字段，统一合并进 fields，避免写错层级被忽略。
            fields_edit = {}
            if isinstance(ed.get("fields"), dict):
                fields_edit.update(ed.pop("fields"))
            for k in list(ed.keys()):
                if k not in ("entity", "fields"):
                    fields_edit[k] = ed.pop(k)
            if fields_edit:
                payload["fields"] = dict(payload.get("fields") or {}, **fields_edit)
        old_party = str(payload.get("party") or "")
        for k, v in ed.items():
            if k == "items" and isinstance(v, list):
                payload["items"] = _merge_item_edits(payload.get("items"), v)
            elif k == "rows" and isinstance(v, list):
                payload["rows"] = _merge_item_edits(payload.get("rows"), v, id_key="billId")
            else:
                payload[k] = v
        if "party" in ed and str(ed.get("party") or "") != old_party:
            payload.pop("organ_id", None)       # 换交易对手 → 解锁 organ_id 重新匹配

        if kind == "finance.create":
            # WP-6 审计：财务单已有 rows 时，只改顶层 amount 会被 resolve 忽略（rows 优先），
            # 造成「改了没生效」。单行 → 精确改写该行；多行 → 必须澄清，禁止静默分配。
            amt_key = next((k for k in ("amount", "total_price", "totalPrice") if k in ed), None)
            rows = payload.get("rows")
            if amt_key and isinstance(rows, list) and rows:
                try:
                    new_amount = round(float(ed[amt_key]), 2)
                except (TypeError, ValueError):
                    new_amount = None
                if new_amount is not None:
                    if len(rows) == 1:
                        row = dict(rows[0])
                        row["eachAmount"] = new_amount
                        payload["rows"] = [row]
                        payload.pop(amt_key, None)
                    else:
                        return make_clarification(
                            "finance.create", "finance",
                            [{"field": "rows", "label": "要修改金额的行"}],
                            question=(f"该财务单有 {len(rows)} 行明细，修改总金额 {new_amount} 无法自动分配到具体行；"
                                      "请指明要改哪一行，或直接编辑对应行金额。"),
                            partial_payload=payload,
                            title="需要指明金额归属行",
                        )

    new_act = _pkg.resolve_action(kind, payload, erp=erp, omni_cfg=omni_cfg)
    if is_clarification(new_act):
        return new_act

    risk = str(new_act.get("risk") or "L1").upper()
    if risk in ("L2", "L3"):
        from .workflow import fetch_live_before   # 延迟导入，避免循环依赖
        live = fetch_live_before(new_act, erp)
        if live is None:
            raise ValueError("无法现查 ERP 当前状态（live_before），零信任补丁已拒绝（fail-closed）")
        new_act["before"] = live
    new_act["diff_from_prev"] = compute_diff(action_draft.get("payload") or {},
                                             new_act.get("payload") or {})
    new_act["before_hash"] = snapshot_hash(new_act.get("before"))
    return new_act


# --------------------------------------------------------------------------
# K4 · merge_concurrent_ops（乐观锁冲突真行级合并，spec/editing-and-edge-cases.md §3）
# --------------------------------------------------------------------------
def _split_live(live_before):
    if isinstance(live_before, dict) and ("head" in live_before or "items" in live_before):
        head = live_before.get("head") or {}
        items = [dict(r) for r in (live_before.get("items") or []) if isinstance(r, dict)]
        return dict(head), items
    return dict(live_before or {}), []


def _row_id(row):
    return str((row or {}).get("id") or "")


def _concurrent_changes(base_head, base_items, live_head, live_items, skip_fields=("id", "updateTime")):
    """他人改动（base → live）：表头字段级 + 明细行级（含新增/删除）。"""
    out = []
    for f in sorted(set(base_head) | set(live_head)):
        if f in skip_fields:
            continue
        if base_head.get(f) != live_head.get(f):
            out.append({"target": "header", "field": f,
                        "base": base_head.get(f), "live_by_other": live_head.get(f)})
    base_by_id = {_row_id(r): r for r in base_items}
    live_by_id = {_row_id(r): r for r in live_items}
    for rid, brow in base_by_id.items():
        lrow = live_by_id.get(rid)
        if lrow is None:
            out.append({"target": f"item:{rid}", "field": "_deleted",
                        "base": brow, "live_by_other": None})
            continue
        for f in sorted(set(brow) | set(lrow)):
            if f == "id":
                continue
            if brow.get(f) != lrow.get(f):
                out.append({"target": f"item:{rid}", "field": f,
                            "base": brow.get(f), "live_by_other": lrow.get(f)})
    for rid, lrow in live_by_id.items():
        if rid not in base_by_id:
            out.append({"target": f"item:{rid}", "field": "_added", "base": None, "live_by_other": lrow})
    return out


def _your_changes(ops, base_head, base_items):
    """我方意图（base → 你的补丁），用于三方对照。"""
    out = []
    base_by_id = {_row_id(r): r for r in base_items}
    for op in (ops.get("header_ops") or []):
        f = op.get("field")
        out.append({"target": "header", "field": f,
                    "base": base_head.get(f), "yours": op.get("value")})
    for op in (ops.get("item_ops") or []):
        rid = str(op.get("id") or "")
        brow = base_by_id.get(rid, {})
        if op.get("op") == "delete":
            out.append({"target": f"item:{rid}", "field": "_deleted", "base": brow, "yours": None})
            continue
        if op.get("op") == "add":
            out.append({"target": "item:new", "field": "_added", "base": None,
                        "yours": op.get("fields") or {}})
            continue
        for f, v in (op.get("fields") or {}).items():
            out.append({"target": f"item:{rid}", "field": f, "base": brow.get(f), "yours": v})
    return out


def merge_concurrent_ops(action, live_before):
    """并发冲突真行级合并。

    - 目标已被他人删除 / 已审核 / 已完成 → `obsolete`（ok=False）；
    - 他人改的是**不同字段/不同行** → 在 live 上精确重放我方 ops，`auto_merged_disjoint`；
    - 他人改了**同一表头字段或同一行 item_id**（或删了我正在改的行）→ `conflict_requires_choice`
      返回三方对照 `conflicts[{target, field, base, live_by_other, yours}]`，**严禁静默覆写**。
    """
    kind = str((action or {}).get("kind") or "")
    ops = dict((action or {}).get("ops") or {})
    live_head, live_items = _split_live(live_before)
    if not live_head and not live_items:
        return {"ok": False, "obsolete": True, "merge_status": "obsolete",
                "message": "目标单据已被其他人删除或不可查，当前修改已失效"}

    status = str(live_head.get("status") or "")
    if status and status != "0":
        return {"ok": False, "obsolete": True, "merge_status": "obsolete",
                "message": f"目标单据已被其他人审核/结案（status={status}），当前修改已失效"}

    base_head = dict(ops.get("base_head") or (action or {}).get("before") or {})
    base_items = [dict(r) for r in (ops.get("base_items") or []) if isinstance(r, dict)]
    concurrent = _concurrent_changes(base_head, base_items, live_head, live_items)
    yours = _your_changes(ops, base_head, base_items)

    our_header_fields = {str(op.get("field")) for op in (ops.get("header_ops") or [])}
    our_row_ids = {str(op.get("id")) for op in (ops.get("item_ops") or []) if op.get("id")}

    yours_by_target = {}
    for y in yours:
        yours_by_target.setdefault((y["target"], y["field"]), y["yours"])

    conflicts = []
    for c in concurrent:
        tgt, f = c["target"], c["field"]
        if tgt == "header":
            if f in our_header_fields:
                conflicts.append({"target": tgt, "field": f, "base": c["base"],
                                  "live_by_other": c["live_by_other"],
                                  "yours": yours_by_target.get((tgt, f))})
        elif tgt.startswith("item:"):
            rid = tgt.split(":", 1)[1]
            if rid in our_row_ids:
                conflicts.append({"target": tgt, "field": f, "base": c["base"],
                                  "live_by_other": c["live_by_other"],
                                  "yours": yours_by_target.get((tgt, f))})

    if conflicts:
        return {"ok": True, "merge_status": "conflict_requires_choice",
                "conflicts": conflicts, "concurrent_diff": concurrent, "your_diff": yours,
                "merged": None,
                "message": "他人与你修改了同一字段/同一行，必须逐项选择「保留我的 / 采纳最新」后重签"}

    if kind in ("bill.update",):
        from .bill import apply_ops_to_state as _apply
    elif kind in ("finance.update",):
        from .finance import apply_ops_to_state as _apply
    else:
        _apply = None

    if _apply is None:
        return {"ok": True, "merge_status": "no_concurrent_change" if not concurrent else "auto_merged_disjoint",
                "conflicts": [], "concurrent_diff": concurrent, "your_diff": yours,
                "merged": {"head": live_head, "items": live_items}}

    st = _apply(live_head, live_items, ops.get("header_ops"), ops.get("item_ops"), erp=None)
    if st["errors"]:
        return {"ok": False, "merge_status": "conflict_requires_choice", "conflicts": [],
                "concurrent_diff": concurrent, "your_diff": yours, "merged": None,
                "errors": st["errors"],
                "message": "合并后状态未通过确定性校验，需人工重新编辑"}
    return {"ok": True,
            "merge_status": "auto_merged_disjoint" if concurrent else "no_concurrent_change",
            "conflicts": [], "concurrent_diff": concurrent, "your_diff": yours,
            "merged": {"head": st["head"], "items": st["rows"], "diff": st["diff"]},
            "warnings": st["warnings"]}
