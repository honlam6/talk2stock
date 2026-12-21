#!/usr/bin/env python3
"""单据审核/反审核（L2）、订单强结案（L2）、作废删单（L3）ActionDraft 与实时乐观锁查询。"""
from ..erp import get_client
from .resolver import resolve_bill_target
from .base import (
    attach_replace_slot,
    bill_before_snapshot,
    compute_diff,
    make_action_draft,
    master_before_snapshot,
    normalize_id_list,
)


def _fetch_target(target_type, number, erp):
    """K2：统一走 resolver（精确单号命中才返回表头；未命中给尾号候选，绝不静默匹配）。"""
    res = resolve_bill_target(target_type, number, erp=erp)
    return res.get("head") if res.get("status") == "ok" else None


def _before_snapshot(head):
    return bill_before_snapshot(head)


def resolve_audit_action(payload, erp=None):
    erp = erp or get_client()
    p = dict(payload or {})
    target_type = "financial" if str(p.get("target_type") or "bill") == "financial" else "bill"
    numbers = normalize_id_list(p.get("numbers") if p.get("numbers") is not None else p.get("number"))
    raw_ids = normalize_id_list(p.get("ids") if p.get("ids") is not None else p.get("id"))
    raw_status = p.get("to_status")
    # 根因修复：过去 `str(p.get("to_status") or "1")` 会把整数 0（反审核）当成缺失，
    # 静默变成 "1"（审核）——写语义反转。缺失/非法一律 fail-closed。
    to_status = "" if raw_status is None or isinstance(raw_status, bool) else str(raw_status).strip()
    reason = str(p.get("reason") or "").strip()
    kind_prefix = "finance" if target_type == "financial" else "bill"
    kind = f"{kind_prefix}.audit" if to_status == "1" else f"{kind_prefix}.unaudit"
    if to_status not in ("0", "1"):
        return attach_replace_slot(make_action_draft(
            "bill.audit", "workflow", "L2", "单据审核状态流转", p, reason=reason,
            errors=["请指定 to_status：'1'=审核，'0'=反审核（当前：%r）" % (raw_status,)]), p)
    reason = reason or ("审核单据" if to_status == "1" else "反审核单据")
    act_label = "审核" if to_status == "1" else "反审核"
    if len(numbers) > 1:
        snaps, ids, errors = [], [], []
        for num in numbers:
            head = _fetch_target(target_type, num, erp)
            if not head:
                errors.append(f"未找到单据 {num}")
                continue
            snap = _before_snapshot(head)
            if to_status == "1" and snap["status"] != "0":
                errors.append(f"单据 {num} 当前状态为 {snap['status']}，仅未审核单据('0')可审核")
            if to_status == "0" and snap["status"] != "1":
                errors.append(f"单据 {num} 当前状态为 {snap['status']}，仅已审核单据('1')可反审核")
            snaps.append(snap)
            ids.append(head.get("id"))
        before_obj = {"items": snaps} if snaps else None
        return attach_replace_slot(make_action_draft(
            kind, "workflow", "L2", f"批量{act_label} {len(numbers)} 张单据",
            {"target_type": target_type, "id": ids, "ids": ids, "numbers": numbers, "to_status": to_status},
            target={"target_type": target_type, "ids": ids, "numbers": numbers},
            before=before_obj,
            diff=[{"field": "status", "before": "batch", "after": to_status}],
            reason=reason,
            summary=f"批量{act_label} {len(numbers)} 张单据：{','.join(numbers[:5])}{'…' if len(numbers) > 5 else ''}",
            errors=errors,
        ), p)
    if not numbers and raw_ids:
        return attach_replace_slot(make_action_draft(
            kind, "workflow", "L2", f"批量{act_label} {len(raw_ids)} 条单据",
            {"target_type": target_type, "id": raw_ids, "ids": raw_ids, "to_status": to_status},
            target={"target_type": target_type, "ids": raw_ids},
            before=None,
            diff=[{"field": "status", "before": "batch", "after": to_status}],
            reason=reason,
            summary=f"批量{act_label} {len(raw_ids)} 条单据（请改用单据编号以生成完整快照）",
            errors=["批量流转请提供单据编号列表 numbers 以生成乐观锁快照"],
        ), p)
    number = numbers[0] if numbers else ""
    if not number:
        return attach_replace_slot(make_action_draft(kind, "workflow", "L2", "单据审核状态流转", p, reason=reason,
                                  errors=["请指定单据编号 number"]), p)
    head = _fetch_target(target_type, number, erp)
    if not head:
        return attach_replace_slot(make_action_draft(kind, "workflow", "L2", f"单据 {number} 状态流转", p, reason=reason,
                                  errors=[f"未找到单据 {number}"]), p)
    snap = _before_snapshot(head)
    cur_status = snap["status"]
    errors = []
    if to_status == "1" and cur_status != "0":
        errors.append(f"单据 {number} 当前状态为 {cur_status}，仅未审核单据('0')可审核")
    if to_status == "0" and cur_status != "1":
        errors.append(f"单据 {number} 当前状态为 {cur_status}，仅已审核单据('1')可反审核")
    diff = compute_diff({"status": cur_status}, {"status": to_status})
    return attach_replace_slot(make_action_draft(
        kind, "workflow", "L2", f"{act_label}单据 {number}",
        {"target_type": target_type, "id": head.get("id"), "number": number, "to_status": to_status},
        target={"target_type": target_type, "id": head.get("id"), "number": number},
        before=snap, diff=diff, reason=reason,
        summary=f"{act_label} {number}（状态 {cur_status} → {to_status}）",
        errors=errors,
    ), p)


def resolve_order_close_action(payload, erp=None):
    erp = erp or get_client()
    p = dict(payload or {})
    numbers = normalize_id_list(p.get("numbers") if p.get("numbers") is not None else p.get("number"))
    raw_ids = normalize_id_list(p.get("ids") if p.get("ids") is not None else p.get("id"))
    order_kind = "purchase" if str(p.get("order_kind") or "sale") == "purchase" else "sale"
    reason = str(p.get("reason") or "强制结案订单").strip()
    if len(numbers) > 1:
        snaps, ids, errors = [], [], []
        for num in numbers:
            head = _fetch_target("bill", num, erp)
            if not head:
                errors.append(f"未找到订单 {num}")
                continue
            snaps.append(_before_snapshot(head))
            ids.append(head.get("id"))
        return attach_replace_slot(make_action_draft(
            "order.close", "workflow", "L2", f"批量强制结案 {len(numbers)} 张订单",
            {"id": ids, "ids": ids, "numbers": numbers, "order_kind": order_kind},
            target={"target_type": "bill", "ids": ids, "numbers": numbers},
            before={"items": snaps} if snaps else None,
            diff=[{"field": "status", "before": "batch", "after": "2"}],
            reason=reason, summary=f"批量强制结案 {len(numbers)} 张订单", errors=errors,
        ), p)
    if not numbers and raw_ids:
        return attach_replace_slot(make_action_draft(
            "order.close", "workflow", "L2", f"批量强制结案 {len(raw_ids)} 张订单",
            {"id": raw_ids, "ids": raw_ids, "order_kind": order_kind},
            target={"target_type": "bill", "ids": raw_ids},
            before=None, diff=[{"field": "status", "before": "batch", "after": "2"}],
            reason=reason, summary=f"批量强制结案 {len(raw_ids)} 张订单",
            errors=["批量结案请提供订单编号列表 numbers 以生成乐观锁快照"],
        ), p)
    number = numbers[0] if numbers else ""
    if not number:
        return attach_replace_slot(make_action_draft("order.close", "workflow", "L2", "强制结案订单", p, reason=reason,
                                  errors=["缺少订单编号 number"]), p)
    head = _fetch_target("bill", number, erp)
    if not head:
        return attach_replace_slot(make_action_draft("order.close", "workflow", "L2", f"强制结案 {number}", p, reason=reason,
                                  errors=[f"未找到订单 {number}"]), p)
    snap = _before_snapshot(head)
    diff = compute_diff({"status": snap["status"]}, {"status": "2"})
    return attach_replace_slot(make_action_draft(
        "order.close", "workflow", "L2", f"强制结案订单 {number}",
        {"id": head.get("id"), "number": number, "order_kind": order_kind},
        target={"target_type": "bill", "id": head.get("id"), "number": number},
        before=snap, diff=diff, reason=reason,
        summary=f"强制结案订单 {number}",
    ), p)


def resolve_void_action(payload, erp=None):
    erp = erp or get_client()
    p = dict(payload or {})
    target_type = "financial" if str(p.get("target_type") or "bill") == "financial" else "bill"
    numbers = normalize_id_list(p.get("numbers") if p.get("numbers") is not None else p.get("number"))
    raw_ids = normalize_id_list(p.get("ids") if p.get("ids") is not None else p.get("id"))
    reason = str(p.get("reason") or "作废删除未审核单据").strip()
    kind_prefix = "finance" if target_type == "financial" else "bill"
    kind = f"{kind_prefix}.void"
    if len(numbers) > 1:
        snaps, ids, errors = [], [], []
        for num in numbers:
            head = _fetch_target(target_type, num, erp)
            if not head:
                errors.append(f"未找到单据 {num}")
                continue
            snap = _before_snapshot(head)
            if snap["status"] != "0":
                errors.append(f"单据 {num} 当前已审核（status={snap['status']}），jshERP 禁止直接删除")
            snaps.append(snap)
            ids.append(head.get("id"))
        return attach_replace_slot(make_action_draft(
            kind, "workflow", "L3", f"批量删除 {len(numbers)} 张未审核单据",
            {"target_type": target_type, "id": ids, "ids": ids, "numbers": numbers},
            target={"target_type": target_type, "ids": ids, "numbers": numbers},
            before={"items": snaps} if snaps else None,
            diff=[{"field": "exists", "before": True, "after": False}],
            reason=reason, summary=f"高危批量删除：{len(numbers)} 张单据",
            warnings=["删除后无法恢复，仅管理员可确认执行"],
            errors=errors, confirm_code=f"批量{len(numbers)}条",
        ), p)
    if not numbers and raw_ids:
        return attach_replace_slot(make_action_draft(
            kind, "workflow", "L3", f"批量删除 {len(raw_ids)} 条单据",
            {"target_type": target_type, "id": raw_ids, "ids": raw_ids},
            target={"target_type": target_type, "ids": raw_ids},
            before=None, diff=[{"field": "exists", "before": True, "after": False}],
            reason=reason, summary=f"高危批量删除：{len(raw_ids)} 条单据",
            warnings=["删除后无法恢复，仅管理员可确认执行"],
            errors=["批量作废请提供单据编号列表 numbers 以生成乐观锁快照"],
            confirm_code=f"批量{len(raw_ids)}条",
        ), p)
    number = numbers[0] if numbers else ""
    if not number:
        return attach_replace_slot(make_action_draft(kind, "workflow", "L3", "作废删除单据", p, reason=reason,
                                  errors=["请提供要作废的单据编号 number"]), p)
    head = _fetch_target(target_type, number, erp)
    if not head:
        return attach_replace_slot(make_action_draft(kind, "workflow", "L3", f"作废 {number}", p, reason=reason,
                                  confirm_code=number, errors=[f"未找到单据 {number}"]), p)
    snap = _before_snapshot(head)
    errors = []
    if snap["status"] != "0":
        errors.append(f"单据 {number} 当前已审核（status={snap['status']}），jshERP 禁止直接删除，请先反审核或开红冲单")
    diff = compute_diff({"exists": True, "status": snap["status"]}, {"exists": False})
    return attach_replace_slot(make_action_draft(
        kind, "workflow", "L3", f"删除未审核单据 {number}",
        {"target_type": target_type, "id": head.get("id"), "number": number},
        target={"target_type": target_type, "id": head.get("id"), "number": number},
        before=snap, diff=diff, reason=reason,
        summary=f"高危删除：{number}（需管理员并输入单号确认）",
        warnings=["删除后无法恢复，仅管理员可确认执行"],
        errors=errors, confirm_code=number,
    ), p)


def fetch_live_before(action, erp):
    """在 L2/L3 提交时现查 ERP 当前状态，供 Gate v2 乐观锁比对 before_hash。"""
    kind = str((action or {}).get("kind") or "")
    target = (action or {}).get("target") or {}
    if kind in ("master.update", "master.toggle"):
        ent, rid = target.get("entity"), target.get("id")
        if ent and rid and hasattr(erp, "master_get"):
            return master_before_snapshot(erp.master_get(ent, int(rid)))
        return None
    tt = "financial" if kind.startswith("finance.") or target.get("target_type") == "financial" else "bill"
    nums = target.get("numbers") or (action.get("payload") or {}).get("numbers")
    if isinstance(nums, list) and len(nums) > 1:
        snaps = []
        for n in nums:
            snap = _before_snapshot(_fetch_target(tt, n, erp))
            if snap is None:
                return None
            snaps.append(snap)
        return {"items": snaps}
    num = target.get("number") or (action.get("payload") or {}).get("number")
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
        ids = p["id"]
        if isinstance(ids, list):
            succeeded, failed = [], []
            for hid in ids:
                r = erp.delete_bill(hid)
                if r.get("ok"):
                    succeeded.append(hid)
                else:
                    failed.append({"id": hid, "message": r.get("message") or "删除失败"})
            if failed:
                return {
                    "ok": False,
                    "partial": bool(succeeded),
                    "succeeded_ids": succeeded,
                    "failed": failed,
                    "message": f"批量作废部分失败：成功 {len(succeeded)} 条，失败 {len(failed)} 条",
                }
            return {"ok": True, "ids": succeeded, "succeeded_ids": succeeded, "failed": []}
        return erp.delete_bill(ids)
    if kind == "finance.void":
        ids = p["id"]
        if isinstance(ids, list):
            succeeded, failed = [], []
            for hid in ids:
                r = erp.delete_financial(hid)
                if r.get("ok"):
                    succeeded.append(hid)
                else:
                    failed.append({"id": hid, "message": r.get("message") or "删除失败"})
            if failed:
                return {
                    "ok": False,
                    "partial": bool(succeeded),
                    "succeeded_ids": succeeded,
                    "failed": failed,
                    "message": f"批量作废部分失败：成功 {len(succeeded)} 条，失败 {len(failed)} 条",
                }
            return {"ok": True, "ids": succeeded, "succeeded_ids": succeeded, "failed": []}
        return erp.delete_financial(ids)
    return {"ok": False, "message": f"不支持的流转操作：{kind}"}
