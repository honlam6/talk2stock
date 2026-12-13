#!/usr/bin/env python3
"""单据审核/反审核（L2）、订单强结案（L2）、作废删单（L3）ActionDraft 与实时乐观锁查询。"""
from ..erp import get_client
from .base import compute_diff, make_action_draft


def _fetch_target(target_type, number, erp):
    if target_type == "financial":
        d = erp.financial_detail_by_number(number) if hasattr(erp, "financial_detail_by_number") else None
        return (d or {}).get("head")
    d = erp.bill_detail_by_number(number) if hasattr(erp, "bill_detail_by_number") else None
    return (d or {}).get("head")


def _before_snapshot(head):
    if not isinstance(head, dict):
        return None
    return {
        "id": head.get("id"),
        "number": head.get("number") or head.get("billNo") or "",
        "status": str(head.get("status") or ""),
        "totalPrice": head.get("totalPrice"),
        "remark": head.get("remark") or "",
    }


def resolve_audit_action(payload, erp=None):
    erp = erp or get_client()
    p = dict(payload or {})
    target_type = "financial" if str(p.get("target_type") or "bill") == "financial" else "bill"
    number = str(p.get("number") or "").strip()
    to_status = str(p.get("to_status") or "1").strip()
    reason = str(p.get("reason") or ("审核单据" if to_status == "1" else "反审核单据")).strip()
    kind = f"{target_type}.audit" if to_status == "1" else f"{target_type}.unaudit"
    if to_status not in ("0", "1"):
        return make_action_draft(kind, "workflow", "L2", "单据审核状态流转", p, reason=reason,
                                 errors=[f"非法目标状态 {to_status}，仅支持 '1'（审核）或 '0'（反审核）"])
    if not number:
        return make_action_draft(kind, "workflow", "L2", "单据审核状态流转", p, reason=reason,
                                 errors=["请指定单据编号 number"])
    head = _fetch_target(target_type, number, erp)
    if not head:
        return make_action_draft(kind, "workflow", "L2", f"单据 {number} 状态流转", p, reason=reason,
                                 errors=[f"未找到单据 {number}"])
    snap = _before_snapshot(head)
    cur_status = snap["status"]
    errors = []
    if to_status == "1" and cur_status != "0":
        errors.append(f"单据 {number} 当前状态为 {cur_status}，仅未审核单据('0')可审核")
    if to_status == "0" and cur_status != "1":
        errors.append(f"单据 {number} 当前状态为 {cur_status}，仅已审核单据('1')可反审核")
    diff = compute_diff({"status": cur_status}, {"status": to_status})
    act_label = "审核" if to_status == "1" else "反审核"
    return make_action_draft(
        kind, "workflow", "L2", f"{act_label}单据 {number}",
        {"target_type": target_type, "id": head.get("id"), "number": number, "to_status": to_status},
        target={"target_type": target_type, "id": head.get("id"), "number": number},
        before=snap, diff=diff, reason=reason,
        summary=f"{act_label} {number}（状态 {cur_status} → {to_status}）",
        errors=errors,
    )


def resolve_order_close_action(payload, erp=None):
    erp = erp or get_client()
    p = dict(payload or {})
    number = str(p.get("number") or "").strip()
    order_kind = "purchase" if str(p.get("order_kind") or "sale") == "purchase" else "sale"
    reason = str(p.get("reason") or "强制结案订单").strip()
    if not number:
        return make_action_draft("order.close", "workflow", "L2", "强制结案订单", p, reason=reason,
                                 errors=["缺少订单编号 number"])
    head = _fetch_target("bill", number, erp)
    if not head:
        return make_action_draft("order.close", "workflow", "L2", f"强制结案 {number}", p, reason=reason,
                                 errors=[f"未找到订单 {number}"])
    snap = _before_snapshot(head)
    diff = compute_diff({"status": snap["status"]}, {"status": "2"})
    return make_action_draft(
        "order.close", "workflow", "L2", f"强制结案订单 {number}",
        {"id": head.get("id"), "number": number, "order_kind": order_kind},
        target={"target_type": "bill", "id": head.get("id"), "number": number},
        before=snap, diff=diff, reason=reason,
        summary=f"强制结案订单 {number}",
    )


def resolve_void_action(payload, erp=None):
    erp = erp or get_client()
    p = dict(payload or {})
    target_type = "financial" if str(p.get("target_type") or "bill") == "financial" else "bill"
    number = str(p.get("number") or "").strip()
    reason = str(p.get("reason") or "作废删除未审核单据").strip()
    kind = f"{target_type}.void"
    if not number:
        return make_action_draft(kind, "workflow", "L3", "作废删除单据", p, reason=reason,
                                 errors=["请提供要作废的单据编号 number"])
    head = _fetch_target(target_type, number, erp)
    if not head:
        return make_action_draft(kind, "workflow", "L3", f"作废 {number}", p, reason=reason,
                                 confirm_code=number, errors=[f"未找到单据 {number}"])
    snap = _before_snapshot(head)
    errors = []
    if snap["status"] != "0":
        errors.append(f"单据 {number} 当前已审核（status={snap['status']}），jshERP 禁止直接删除，请先反审核或开红冲单")
    diff = compute_diff({"exists": True, "status": snap["status"]}, {"exists": False})
    return make_action_draft(
        kind, "workflow", "L3", f"删除未审核单据 {number}",
        {"target_type": target_type, "id": head.get("id"), "number": number},
        target={"target_type": target_type, "id": head.get("id"), "number": number},
        before=snap, diff=diff, reason=reason,
        summary=f"高危删除：{number}（需管理员并输入单号确认）",
        warnings=["删除后无法恢复，仅管理员可确认执行"],
        errors=errors, confirm_code=number,
    )


def fetch_live_before(action, erp):
    """在 L2/L3 提交时现查 ERP 当前状态，供 Gate v2 乐观锁比对 before_hash。"""
    kind = str((action or {}).get("kind") or "")
    target = (action or {}).get("target") or {}
    if kind in ("master.update", "master.toggle"):
        ent, rid = target.get("entity"), target.get("id")
        if ent and rid and hasattr(erp, "master_get"):
            return erp.master_get(ent, int(rid))
        return None
    num = target.get("number") or (action.get("payload") or {}).get("number")
    tt = "financial" if kind.startswith("finance.") or target.get("target_type") == "financial" else "bill"
    if num:
        return _before_snapshot(_fetch_target(tt, num, erp))
    return None


def execute_workflow_action(action, erp):
    kind = action.get("kind")
    p = action.get("payload") or {}
    if kind in ("bill.audit", "bill.unaudit"):
        return erp.set_bill_status(p["id"], p["to_status"])
    if kind in ("finance.audit", "finance.unaudit"):
        return erp.set_financial_status(p["id"], p["to_status"])
    if kind == "order.close":
        return erp.force_close_orders(p["id"], kind=p.get("order_kind") or "sale")
    if kind == "bill.void":
        return erp.delete_bill(p["id"])
    if kind == "finance.void":
        return erp.delete_financial(p["id"])
    return {"ok": False, "message": f"不支持的流转操作：{kind}"}
