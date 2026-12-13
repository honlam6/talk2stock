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


def snapshot_hash(before):
    if not before:
        return ""
    return gatemod.digest_of(before)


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
    if r == "L3" and not str(action.get("confirm_code") or "").strip():
        errs.append("L3 高危操作缺少二次确认码（confirm_code）")
    errs.extend(str(e) for e in (action.get("errors") or []) if e)
    return errs
