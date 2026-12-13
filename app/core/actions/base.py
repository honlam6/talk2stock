#!/usr/bin/env python3
"""ActionDraft 统一数据结构、Diff 计算与快照哈希（ADR-20）。"""
import uuid

from .. import gate as gatemod

ACTION_KINDS = (
    "bill.create",
    "bill.update",
    "bill.audit",
    "bill.unaudit",
    "bill.void",
    "order.close",
    "finance.create",
    "finance.update",
    "finance.audit",
    "finance.unaudit",
    "finance.void",
    "master.create",
    "master.update",
    "master.toggle",
)

RISK_LEVELS = ("L1", "L2", "L3")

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


def make_action_draft(kind, domain, risk, title, payload, target=None,
                      before=None, diff=None, reason="", summary="",
                      warnings=None, errors=None, confirm_code=""):
    if kind not in ACTION_KINDS:
        raise ValueError(f"未知 ActionDraft kind：{kind}")
    r = str(risk or "L1").upper()
    if r == "L4" or r not in RISK_LEVELS:
        raise ValueError(f"非法或禁止的风险等级：{r}")
    return {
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
    }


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
